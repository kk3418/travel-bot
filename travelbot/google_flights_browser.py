"""Playwright-controlled browser transport for Google Flights.

Google's ``GetShoppingResults`` RPC requires a browser-signed
``x-goog-batchexecute-bgr`` header.  The signature is produced by the search
page's obfuscated ``ridgeslice`` challenge VM, which only produces accepted
tokens in a real browser environment (``navigator.webdriver`` must be false).
This module therefore launches the raw browser executable (Playwright-managed
full Chromium by default, or an optional system Chrome/Chromium), connects to
it through Playwright's ``connect_over_cdp`` and a fresh browser context, and:

* runs an offline page (routed locally, no external network) to sign one or
  more ``f.req`` request bodies for the pure-HTTP transport; or
* loads the real Google Flights search page, clicks "查看更多航班" until the
  list is complete, and captures the ``GetShoppingResults`` response bodies
  as the full-page fallback.

The default ``playwright.chromium.launch(headless=True)`` headless-shell is
intentionally not used because it exposes automation fingerprints
(``navigator.webdriver`` / missing ``window.chrome``) that Google rejects or
degrades.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .google_flights_query import GoogleFlightsQuery

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
)
_LOAD_MORE_JS = """(() => {
  const buttons = Array.from(document.querySelectorAll('button[aria-label],button,[role=button]'));
  const target = buttons.find(b => {
    const label = ((b.getAttribute && b.getAttribute('aria-label')) || '') + ' ' + (b.innerText || '');
    const rect = b.getBoundingClientRect ? b.getBoundingClientRect() : {width: 1, height: 1};
    return /查看更多航班/.test(label) && rect.width > 0 && rect.height > 0;
  });
  if (!target) return false;
  target.scrollIntoView();
  target.click();
  return true;
})()"""
_STATE_JS = """(() => {
  const text = document.body ? document.body.innerText : '';
  const found = text.match(/找到\\s*(\\d+)\\s*項結果/);
  const nores = /找不到任何結果|找不到任何直達|沒有找到任何結果|找不到符合|No results found/i.test(text);
  const pageError = /糟糕！系統發生錯誤|Something went wrong|系統發生錯誤/i.test(text);
  const buttons = Array.from(document.querySelectorAll('button[aria-label],button,[role=button]'));
  const hasButton = buttons.some(b => {
    const label = ((b.getAttribute && b.getAttribute('aria-label')) || '') + ' ' + (b.innerText || '');
    const rect = b.getBoundingClientRect ? b.getBoundingClientRect() : {width: 1, height: 1};
    return /查看更多航班/.test(label) && rect.width > 0 && rect.height > 0;
  });
  return {
    title: document.title || '',
    url: location.href || '',
    found: found ? Number(found[1]) : null,
    nores: nores,
    pageError: pageError,
    hasButton: hasButton,
    items: document.querySelectorAll('li.pIav2d').length,
    textHead: text.slice(0, 400),
  };
})()"""
_OFFLINE_SIGN_JS = """async ({mnsUbf, cases, timeoutMs}) => {
  const arr = JSON.parse('[' + mnsUbf.slice(4));
  (0, eval)(arr[5][5]);
  const out = [];
  for (const [name, fReq] of cases) {
    const t0 = performance.now();
    try {
      const inst = new window.ridgeslice.gc(arr[0]);
      const t1 = performance.now();
      const sig = await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('timeout')), timeoutMs);
        try {
          inst.ply((v) => { clearTimeout(timer); resolve(v); }, true, {mgGpzd: fReq});
        } catch (e) {
          clearTimeout(timer);
          reject(e);
        }
      });
      const text = String(sig);
      out.push({
        name,
        ok: true,
        sig: text,
        len: text.length,
        gcMs: t1 - t0,
        plyMs: performance.now() - t0,
      });
    } catch (e) {
      out.push({name, ok: false, error: String(e)});
    }
  }
  return out;
}"""
_OFFLINE_BSCFRAME_HTML = "<!DOCTYPE html>"
_CHALLENGE_TEXT = re.compile(
    r"Verifying\.\.\.|unusual traffic|系統偵測到您的電腦網路送出的流量有異常情況|"
    r"我們的系統偵測到您的電腦網路送出的流量有異常情況|automated queries",
    re.IGNORECASE,
)
_LANDING_TEXT = re.compile(
    r"搜尋全球便宜航班並預訂機票|Find cheap flights|搜尋全球航班",
    re.IGNORECASE,
)


class GoogleFlightsBrowserError(RuntimeError):
    """The browser transport failed or the page was not a usable results page."""


@dataclass(frozen=True)
class BrowserFetchResult:
    rpc_responses: tuple[str, ...]
    no_results: bool = False
    result_count: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class SignedSignature:
    name: str
    header: str = field(repr=False)
    gc_ms: float = 0.0
    ply_ms: float = 0.0
    sig_length: int = 0


def _desktop_user_agent(product_version: str | None) -> str:
    version = "120.0.0.0"
    if product_version:
        match = re.search(r"(\d+)", product_version)
        if match:
            version = f"{match.group(1)}.0.0.0"
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{version} Safari/537.36"
    )


_PLAYWRIGHT_EXECUTABLE_CACHE: dict[str, str] = {}
_PLAYWRIGHT_EXECUTABLE_LOCK = threading.Lock()


def _discover_playwright_executable_path(browsers_path: str | None) -> str | None:
    """Return Playwright's managed full Chromium executable when installed.

    Only successful paths are cached, so installing Chromium later does not
    require a process restart (a cached ``None`` would never recover).
    """
    cache_key = browsers_path or ""
    with _PLAYWRIGHT_EXECUTABLE_LOCK:
        cached = _PLAYWRIGHT_EXECUTABLE_CACHE.get(cache_key)
    if _is_executable(cached):
        return cached
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None
    try:
        with sync_playwright() as playwright:
            executable = playwright.chromium.executable_path
    except Exception:
        return None
    if _is_executable(executable):
        with _PLAYWRIGHT_EXECUTABLE_LOCK:
            _PLAYWRIGHT_EXECUTABLE_CACHE[cache_key] = executable
        return executable
    return None


def _playwright_executable_path() -> str | None:
    return _discover_playwright_executable_path(
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    )


def _is_executable(candidate: str | None) -> bool:
    return bool(
        candidate
        and Path(candidate).is_file()
        and os.access(candidate, os.X_OK)
    )


def find_chrome_executable(override: str | None = None) -> str:
    """Resolve the browser executable to launch for Playwright control.

    Priority: explicit override -> TRAVEL_BOT_CHROME_PATH -> Playwright-managed
    full Chromium -> system Chrome/Chromium candidates.  Explicit overrides do
    not start the Playwright driver eagerly; the managed path lookup is cached.
    """
    early_candidates: list[str | None] = [override]
    env_path = os.environ.get("TRAVEL_BOT_CHROME_PATH")
    if env_path:
        early_candidates.append(env_path)
    for candidate in early_candidates:
        if _is_executable(candidate):
            return candidate
    playwright_path = _playwright_executable_path()
    if _is_executable(playwright_path):
        return playwright_path
    system_candidates: list[str | None] = list(_CHROME_CANDIDATES)
    system_candidates.extend(
        [
            shutil.which("google-chrome"),
            shutil.which("google-chrome-stable"),
            shutil.which("chromium"),
            shutil.which("chromium-browser"),
        ]
    )
    for candidate in system_candidates:
        if _is_executable(candidate):
            return candidate
    raise GoogleFlightsBrowserError(
        "找不到可用的瀏覽器執行檔；請執行 `python -m playwright install chromium`，"
        "或安裝 Google Chrome／Chromium，或設定 TRAVEL_BOT_CHROME_PATH；"
        "安裝後請重新啟動服務。"
    )


find_browser_executable = find_chrome_executable


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Google Flights browser request timed out.")
    return remaining


def _wait_for_devtools(
    port: int, process: subprocess.Popen[bytes], *, deadline: float
) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    version_url = f"http://127.0.0.1:{port}/json/version"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise GoogleFlightsBrowserError(
                "Browser exited before its DevTools endpoint was ready."
            )
        try:
            with opener.open(version_url, timeout=0.5) as response:
                data = json.load(response)
            ws_url = data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
            if isinstance(ws_url, str) and ws_url:
                return ws_url
        except Exception:
            time.sleep(0.05)
    raise TimeoutError("Browser DevTools endpoint did not become ready.")


class _BrowserDeadlineWatchdog:
    """Kill the raw browser process group when the hard deadline expires.

    Playwright's ``response.text()`` and ``page.evaluate()`` calls do not
    accept a timeout (the driver uses ``NO_TIMEOUT``), so a stuck page or
    body would otherwise block the worker thread forever.  Killing the browser
    process group unblocks any pending driver call and lets the session's
    ``finally`` cleanup run.
    """

    def __init__(self, process: Any, *, deadline: float) -> None:
        self._process = process
        self._deadline = deadline
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.timed_out = False

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="travelbot-browser-deadline", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        wait_seconds = max(0.0, self._deadline - time.monotonic())
        if self._stop_event.wait(wait_seconds):
            return
        self.timed_out = True
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except Exception:
            try:
                self._process.kill()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=0.5)


@contextmanager
def _raw_browser_session(
    executable: str,
    *,
    deadline: float,
) -> Iterator[Any]:
    """Launch raw browser + Playwright CDP connection with guaranteed cleanup."""
    profile_dir = tempfile.mkdtemp(prefix="travelbot-browser-")
    port = _free_port()
    process: subprocess.Popen[bytes] | None = None
    playwright_context: Any = None
    browser: Any = None
    watchdog: _BrowserDeadlineWatchdog | None = None
    try:
        try:
            process = subprocess.Popen(
                [
                    executable,
                    "--headless=new",
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--use-mock-keychain",
                    "--lang=zh-TW",
                    "--window-size=1280,2400",
                    "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise GoogleFlightsBrowserError(
                f"無法啟動瀏覽器：{error}"
            ) from error
        watchdog = _BrowserDeadlineWatchdog(process, deadline=deadline)
        watchdog.start()
        try:
            ws_url = _wait_for_devtools(port, process, deadline=deadline)
        except TimeoutError as error:
            raise GoogleFlightsBrowserError(
                "Google Flights browser request timed out."
            ) from error
        try:
            from playwright.sync_api import sync_playwright
        except Exception as error:
            raise GoogleFlightsBrowserError(
                "找不到 Playwright 套件；請執行 `pip install -e .` 後再執行 "
                "`python -m playwright install chromium`。"
            ) from error
        try:
            playwright_context = sync_playwright()
            playwright = playwright_context.__enter__()
            timeout_ms = max(1000, int(_remaining(deadline) * 1000))
            browser = playwright.chromium.connect_over_cdp(
                ws_url, timeout=timeout_ms
            )
        except Exception as error:
            if isinstance(error, GoogleFlightsBrowserError):
                raise
            if isinstance(error, TimeoutError):
                raise
            raise GoogleFlightsBrowserError(
                f"無法透過 Playwright 控制瀏覽器：{error}"
            ) from error
        try:
            yield browser
        except Exception as error:
            if watchdog is not None and watchdog.timed_out:
                raise GoogleFlightsBrowserError(
                    "Google Flights browser request timed out."
                ) from error
            raise
        else:
            if watchdog is not None and watchdog.timed_out:
                raise GoogleFlightsBrowserError(
                    "Google Flights browser request timed out."
                )
    finally:
        if watchdog is not None:
            watchdog.stop()
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright_context is not None:
            try:
                playwright_context.__exit__(None, None, None)
            except Exception:
                pass
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=1.0)
            except Exception:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except Exception:
                    pass
                try:
                    process.wait(timeout=1.0)
                except Exception:
                    pass
        shutil.rmtree(profile_dir, ignore_errors=True)


class _PlaywrightPageAdapter:
    """Adapter exposing Playwright page/CDP operations to the page runner."""

    def __init__(self, page: Any, *, deadline: float) -> None:
        self._page = page
        self._deadline = deadline
        self._responses: list[Any] = []
        self._failures: list[str] = []
        self._aborted_urls: set[str] = set()
        self._pending_count = 0
        page.on("request", self._on_request)
        page.on("response", self._on_response)
        page.on("requestfinished", self._on_request_finished)
        page.on("requestfailed", self._on_request_failed)

    @staticmethod
    def _is_rpc_url(url: Any) -> bool:
        return isinstance(url, str) and "GetShoppingResults" in url

    def _on_request(self, request: Any) -> None:
        if self._is_rpc_url(getattr(request, "url", "")):
            self._pending_count += 1

    def _on_response(self, response: Any) -> None:
        if self._is_rpc_url(getattr(response, "url", "")):
            self._responses.append(response)

    def _on_request_finished(self, request: Any) -> None:
        if self._is_rpc_url(getattr(request, "url", "")):
            self._pending_count = max(0, self._pending_count - 1)

    def _on_request_failed(self, request: Any) -> None:
        url = getattr(request, "url", "")
        if not self._is_rpc_url(url):
            return
        self._pending_count = max(0, self._pending_count - 1)
        failure = getattr(request, "failure", None) or ""
        if "ERR_ABORTED" in str(failure):
            if isinstance(url, str):
                self._aborted_urls.add(url)
            return
        self._failures.append(
            "Google Flights RPC failed: " f"{failure or 'network error'}."
        )

    def has_pending(self) -> bool:
        return self._pending_count > 0

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Google Flights browser request timed out.")
        return remaining

    def navigate(self, url: str) -> None:
        timeout_ms = max(1000, int(self._remaining() * 1000))
        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as error:
            if isinstance(error, TimeoutError):
                raise
            raise GoogleFlightsBrowserError(
                f"Google Flights page navigation failed: {error}"
            ) from error
        self._remaining()

    def poll(self, timeout: float) -> list[tuple[str, str]]:
        self._remaining()
        if timeout > 0:
            self._page.wait_for_timeout(max(1, int(timeout * 1000)))
            self._remaining()
        events: list[tuple[str, str]] = []
        while self._responses:
            response = self._responses.pop(0)
            url = getattr(response, "url", "")
            if url in self._aborted_urls:
                self._aborted_urls.discard(url)
                continue
            status = getattr(response, "status", None)
            if status != 200:
                events.append(
                    (
                        "failure",
                        f"Google Flights RPC returned HTTP {status}.",
                    )
                )
                continue
            self._remaining()
            try:
                body = response.text()
            except Exception as error:
                raise GoogleFlightsBrowserError(
                    f"Google Flights RPC body could not be read: {error}"
                ) from error
            self._remaining()
            if not isinstance(body, str) or not body:
                raise GoogleFlightsBrowserError(
                    "Browser returned an empty Google Flights RPC body."
                )
            events.append(("body", body))
        while self._failures:
            events.append(("failure", self._failures.pop(0)))
        return events

    def state(self) -> dict[str, Any]:
        self._remaining()
        value = self._page.evaluate(_STATE_JS)
        self._remaining()
        return value if isinstance(value, dict) else {}

    def click_load_more(self) -> bool:
        self._remaining()
        clicked = bool(self._page.evaluate(_LOAD_MORE_JS))
        self._remaining()
        return clicked


class _PageRunner:
    """Drive a Playwright page until complete results or a classified error."""

    def __init__(
        self,
        adapter: Any,
        *,
        deadline: float,
    ) -> None:
        self._adapter = adapter
        self._deadline = deadline
        self._rpc_bodies: list[str] = []
        self._rpc_failures: list[str] = []
        self._result_count: int | None = None

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Google Flights browser request timed out.")
        return remaining

    def _process_events(self, events: list[tuple[str, str]]) -> None:
        for kind, text in events:
            if kind == "body":
                if not text:
                    raise GoogleFlightsBrowserError(
                        "Browser returned an empty Google Flights RPC body."
                    )
                self._rpc_bodies.append(text)
            elif kind == "failure":
                self._rpc_failures.append(text)

    def _pump(self, timeout: float = 0.15) -> None:
        self._process_events(self._adapter.poll(timeout))

    def _state(self) -> dict[str, Any]:
        value = self._adapter.state()
        return value if isinstance(value, dict) else {}

    def _check_challenge(self, state: dict[str, Any]) -> None:
        url = str(state.get("url", ""))
        text = str(state.get("textHead", "")) + " " + str(state.get("title", ""))
        if "/sorry/index" in url or _CHALLENGE_TEXT.search(text):
            raise GoogleFlightsBrowserError(
                "Google Flights served a verification or unusual-traffic page."
            )
        if bool(state.get("pageError")):
            raise GoogleFlightsBrowserError(
                "Google Flights search page reported an error."
            )

    def run(self, query: GoogleFlightsQuery) -> BrowserFetchResult:
        self._adapter.navigate(query.url())
        started = time.monotonic()
        last_state: dict[str, Any] | None = None
        stable = 0
        clicks = 0
        clicked_signature: tuple[object, ...] | None = None
        more_wait_since: float | None = None
        while time.monotonic() < self._deadline:
            self._pump()
            try:
                state = self._state()
            except GoogleFlightsBrowserError:
                raise
            except TimeoutError:
                raise
            except Exception:
                continue
            self._check_challenge(state)
            found = state.get("found")
            if isinstance(found, int):
                self._result_count = found
            nores = bool(state.get("nores"))
            has_button = bool(state.get("hasButton"))
            url = str(state.get("url", ""))
            text_head = str(state.get("textHead", ""))
            if (
                url
                and "google.com" not in url
                and time.monotonic() - started > 2.0
            ):
                raise GoogleFlightsBrowserError(
                    "Google Flights redirected to an unexpected page."
                )
            if found is None and not nores and not self._rpc_bodies:
                if _LANDING_TEXT.search(
                    str(state.get("title", "")) + " " + text_head
                ):
                    raise GoogleFlightsBrowserError(
                        "Google Flights loaded a landing page instead of search results."
                    )
                if "sgsync" in url and time.monotonic() - started > 5.0:
                    raise GoogleFlightsBrowserError(
                        "Google Flights stayed on the unusual-traffic redirect."
                    )
                if time.monotonic() - started > 10.0:
                    raise GoogleFlightsBrowserError(
                        "Google Flights search page did not produce results."
                    )
                self._pump()
                continue

            if found is not None:
                if has_button:
                    if self._adapter.has_pending():
                        self._pump()
                        continue
                    signature = (found, state.get("items", 0))
                    if clicked_signature != signature:
                        if clicks >= 6:
                            raise GoogleFlightsBrowserError(
                                "Google Flights still had more results after "
                                "repeated load-more clicks."
                            )
                        self._pump(0.05)
                        clicked = self._adapter.click_load_more()
                        if clicked:
                            clicks += 1
                            clicked_signature = signature
                            more_wait_since = time.monotonic()
                            stable = 0
                            last_state = None
                            continue
                    if (
                        more_wait_since is not None
                        and time.monotonic() - more_wait_since > 8.0
                        and clicked_signature == signature
                    ):
                        raise GoogleFlightsBrowserError(
                            "Google Flights did not load more results after clicking."
                        )
                else:
                    if self._adapter.has_pending():
                        self._pump()
                        continue
                    if state == last_state:
                        stable += 1
                    else:
                        stable = 1
                        last_state = state
                    if stable >= 2:
                        break
            elif nores:
                if self._adapter.has_pending():
                    self._pump()
                    continue
                if state == last_state:
                    stable += 1
                else:
                    stable = 1
                    last_state = state
                if stable >= 2:
                    break
            self._pump()
        else:
            raise GoogleFlightsBrowserError(
                "Google Flights browser request timed out."
            )

        final_wait = time.monotonic() + min(2.0, self._remaining())
        while self._adapter.has_pending() and time.monotonic() < final_wait:
            self._pump(0.1)
        if self._adapter.has_pending():
            raise GoogleFlightsBrowserError(
                "Google Flights RPC did not finish before completion."
            )
        self._pump(0)
        if self._rpc_failures:
            raise GoogleFlightsBrowserError(self._rpc_failures[0])
        if not self._rpc_bodies:
            try:
                state = self._state()
            except Exception:
                state = {}
            if bool(state.get("nores")):
                return BrowserFetchResult(
                    rpc_responses=(), no_results=True, result_count=0
                )
            raise GoogleFlightsBrowserError(
                "Browser did not receive any Google Flights RPC response."
            )
        return BrowserFetchResult(
            rpc_responses=tuple(self._rpc_bodies),
            result_count=self._result_count,
        )


def _new_browser_context(browser: Any) -> Any:
    return browser.new_context(
        locale="zh-TW",
        timezone_id="Asia/Taipei",
        viewport={"width": 1280, "height": 2400},
    )


def _wrap_browser_operation(error: Exception) -> GoogleFlightsBrowserError:
    if isinstance(error, GoogleFlightsBrowserError):
        return error
    if isinstance(error, TimeoutError):
        return GoogleFlightsBrowserError(
            "Google Flights browser request timed out."
        )
    text = str(error)
    if "Executable doesn't exist" in text:
        return GoogleFlightsBrowserError(
            "找不到可用的 Chromium 執行檔；請執行 "
            "`python -m playwright install chromium` 或設定 "
            "TRAVEL_BOT_CHROME_PATH。"
        )
    return GoogleFlightsBrowserError(
        f"Google Flights browser request failed: {text}"
    )


def fetch_page_with_browser(
    query: GoogleFlightsQuery,
    *,
    timeout_seconds: float = 30.0,
    browser_path: str | None = None,
) -> BrowserFetchResult:
    """Load Google Flights in a Playwright-controlled browser and capture RPCs."""
    deadline = time.monotonic() + max(0.05, timeout_seconds)
    executable = find_chrome_executable(browser_path)
    context: Any = None
    try:
        with _raw_browser_session(executable, deadline=deadline) as browser:
            try:
                context = _new_browser_context(browser)
                page = context.new_page()
                remaining_ms = max(1000, int(_remaining(deadline) * 1000))
                page.set_default_timeout(remaining_ms)
                cdp = context.new_cdp_session(page)
                cdp.send(
                    "Network.enable",
                    {
                        "maxTotalBufferSize": 200 * 1024 * 1024,
                        "maxResourceBufferSize": 100 * 1024 * 1024,
                    },
                )
                user_agent = _desktop_user_agent(
                    getattr(browser, "version", "")
                )
                cdp.send(
                    "Network.setUserAgentOverride",
                    {
                        "userAgent": user_agent,
                        "acceptLanguage": "zh-TW,zh;q=0.9,en;q=0.8",
                    },
                )
                try:
                    cdp.send("Emulation.setLocaleOverride", {"locale": "zh-TW"})
                except Exception:
                    pass
                adapter = _PlaywrightPageAdapter(page, deadline=deadline)
                return _PageRunner(adapter, deadline=deadline).run(query)
            except Exception as error:
                raise _wrap_browser_operation(error) from error
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass


def fetch_page_with_chrome(
    query: GoogleFlightsQuery,
    *,
    timeout_seconds: float = 30.0,
    chrome_path: str | None = None,
) -> BrowserFetchResult:
    """Backward-compatible alias for the Playwright browser transport."""
    return fetch_page_with_browser(
        query,
        timeout_seconds=timeout_seconds,
        browser_path=chrome_path,
    )


def sign_freqs_with_browser(
    html: str,
    page_url: str,
    mns_ubf: str,
    cases: list[tuple[str, str]],
    *,
    timeout_seconds: float = 20.0,
    browser_path: str | None = None,
) -> list[SignedSignature]:
    """Run the ``ridgeslice`` VM in an offline browser page to sign requests."""
    if not cases:
        return []
    deadline = time.monotonic() + max(0.05, timeout_seconds)
    executable = find_chrome_executable(browser_path)
    context: Any = None
    try:
        with _raw_browser_session(executable, deadline=deadline) as browser:
            try:
                context = _new_browser_context(browser)
                page = context.new_page()
                remaining_ms = max(1000, int(_remaining(deadline) * 1000))
                page.set_default_timeout(remaining_ms)

                def route(run_route: Any) -> None:
                    url = run_route.request.url
                    if (
                        run_route.request.resource_type == "document"
                        and "/travel/flights" in url
                    ):
                        run_route.fulfill(
                            status=200,
                            content_type="text/html; charset=utf-8",
                            body=html,
                        )
                    elif "/_/FlightsFrontendUi/bscframe" in url:
                        run_route.fulfill(
                            status=200,
                            content_type="text/html; charset=utf-8",
                            body=_OFFLINE_BSCFRAME_HTML,
                        )
                    else:
                        run_route.fulfill(
                            status=200,
                            content_type="text/javascript",
                            body="",
                        )

                page.route("**/*", route)
                page.goto(
                    page_url,
                    wait_until="domcontentloaded",
                    timeout=remaining_ms,
                )
                _remaining(deadline)
                wait_ms = min(250, max(0, int(_remaining(deadline) * 1000)))
                if wait_ms > 0:
                    page.wait_for_timeout(wait_ms)
                _remaining(deadline)
                timeout_ms = min(8000, max(1000, int(_remaining(deadline) * 1000)))
                raw_results = page.evaluate(
                    _OFFLINE_SIGN_JS,
                    {
                        "mnsUbf": mns_ubf,
                        "cases": [[name, freq] for name, freq in cases],
                        "timeoutMs": timeout_ms,
                    },
                )
                _remaining(deadline)
            except Exception as error:
                raise _wrap_browser_operation(error) from error
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
    if not isinstance(raw_results, list):
        raise GoogleFlightsBrowserError(
            "Google Flights signing page returned an unexpected result."
        )
    by_name: dict[str, dict[str, Any]] = {}
    for item in raw_results:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            by_name[item["name"]] = item
    signatures: list[SignedSignature] = []
    for name, _freq in cases:
        item = by_name.get(name)
        if item is None:
            raise GoogleFlightsBrowserError(
                "Google Flights signing page omitted a signature."
            )
        if not item.get("ok"):
            raise GoogleFlightsBrowserError(
                "Google Flights 簽章失敗："
                f"{item.get('error') or 'unknown error'}"
            )
        sig = item.get("sig")
        if not isinstance(sig, str) or not sig:
            raise GoogleFlightsBrowserError(
                "Google Flights signing page returned an empty signature."
            )
        try:
            gc_ms = float(item.get("gcMs") or 0.0)
            ply_ms = float(item.get("plyMs") or 0.0)
        except (TypeError, ValueError):
            gc_ms = 0.0
            ply_ms = 0.0
        header = json.dumps(
            [
                sig,
                None,
                None,
                int(round(ply_ms)),
                int(round(gc_ms)),
                None,
                None,
                0,
                "5",
            ],
            separators=(",", ":"),
        )
        signatures.append(
            SignedSignature(
                name=name,
                header=header,
                gc_ms=gc_ms,
                ply_ms=ply_ms,
                sig_length=len(sig),
            )
        )
    return signatures
