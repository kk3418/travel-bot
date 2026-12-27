"""Headless-Chrome transport for Google Flights search pages.

Google's ``GetShoppingResults`` RPC requires a browser-signed
``x-goog-batchexecute-bgr`` header, so plain HTTP clients are rejected with
HTTP 200 payload-less ``ErrorResponse`` code 13.  This module drives a local
headless Chrome through the DevTools Protocol over ``--remote-debugging-pipe``
(Python stdlib only), loads the public search page with a desktop Chrome user
agent, clicks "查看更多航班" until the list is complete, and captures the
``GetShoppingResults`` response bodies for the existing parser.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
    """The Chrome transport failed or the page was not a usable results page."""


@dataclass(frozen=True)
class BrowserFetchResult:
    rpc_responses: tuple[str, ...]
    no_results: bool = False
    result_count: int | None = field(default=None, compare=False)


def find_chrome_executable(override: str | None = None) -> str:
    candidates: list[str | None] = []
    if override:
        candidates.append(override)
    env_path = os.environ.get("TRAVEL_BOT_CHROME_PATH")
    if env_path:
        candidates.append(env_path)
    candidates.extend(_CHROME_CANDIDATES)
    candidates.extend(
        [
            shutil.which("google-chrome"),
            shutil.which("google-chrome-stable"),
            shutil.which("chromium"),
            shutil.which("chromium-browser"),
        ]
    )
    for candidate in candidates:
        if (
            candidate
            and Path(candidate).is_file()
            and os.access(candidate, os.X_OK)
        ):
            return candidate
    raise GoogleFlightsBrowserError(
        "找不到可用的 Google Chrome／Chromium 執行檔；"
        "請安裝 Google Chrome 或設定 TRAVEL_BOT_CHROME_PATH。"
    )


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


class _PipeCdp:
    def __init__(
        self,
        executable: str,
        profile_dir: str,
        *,
        deadline: float,
    ) -> None:
        self._deadline = deadline
        env = dict(os.environ)
        env["CHROME_BIN"] = executable
        shell = 'exec 3<&0 4>&1; exec "$CHROME_BIN" "$@"'
        args = [
            "/bin/sh",
            "-c",
            shell,
            "chrome",
            "--headless=new",
            "--remote-debugging-pipe",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-component-update",
            "--disable-background-networking",
            "--lang=zh-TW",
            "--accept-lang=zh-TW,zh,en",
            "--window-size=1280,2400",
            "about:blank",
        ]
        self._proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        self._condition = threading.Condition()
        self._next_id = 0
        self._responses: dict[int, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._closed = False
        self._buffer = b""
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _remaining(self, timeout: float | None = None) -> float:
        remaining = self._deadline - time.monotonic()
        if timeout is not None:
            remaining = min(remaining, timeout)
        if remaining <= 0:
            raise TimeoutError("Google Flights Chrome request timed out.")
        return remaining

    def _read_loop(self) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            return
        fd = stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._buffer += chunk
            while True:
                separator = self._buffer.find(b"\0")
                if separator < 0:
                    break
                raw = self._buffer[:separator]
                self._buffer = self._buffer[separator + 1 :]
                if not raw.strip():
                    continue
                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                with self._condition:
                    if "id" in message:
                        self._responses[message["id"]] = message
                    elif "method" in message:
                        self._events.append(message)
                    self._condition.notify_all()
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        with self._condition:
            self._next_id += 1
            message_id = self._next_id
        message: dict[str, Any] = {"id": message_id, "method": method}
        if params:
            message["params"] = params
        if session_id is not None:
            message["sessionId"] = session_id
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\0"
        stdin = self._proc.stdin
        if stdin is None:
            raise GoogleFlightsBrowserError("Chrome CDP stdin is closed.")
        try:
            stdin.write(payload)
            stdin.flush()
        except (BrokenPipeError, OSError) as error:
            raise GoogleFlightsBrowserError(
                "Chrome closed the CDP pipe before the command was sent."
            ) from error
        call_deadline = time.monotonic() + self._remaining(timeout)
        with self._condition:
            while message_id not in self._responses:
                if self._closed:
                    raise GoogleFlightsBrowserError(
                        "Chrome closed the CDP pipe unexpectedly."
                    )
                left = call_deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(
                        f"Chrome CDP command {method} timed out."
                    )
                self._condition.wait(left)
            response = self._responses.pop(message_id)
        if "error" in response:
            raise GoogleFlightsBrowserError(
                f"Chrome CDP error in {method}: {response['error']}"
            )
        result = response.get("result", {})
        return result if isinstance(result, dict) else {}

    def take_events(self, timeout: float = 0.0) -> list[dict[str, Any]]:
        wait = min(max(0.0, timeout), max(0.0, self._deadline - time.monotonic()))
        with self._condition:
            if not self._events and wait > 0:
                self._condition.wait(wait)
            events = self._events
            self._events = []
        return events

    def close(self) -> None:
        try:
            if self._proc.poll() is None:
                try:
                    self.send("Browser.close", timeout=1.5)
                except Exception:
                    pass
        finally:
            try:
                self._proc.terminate()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                try:
                    self._proc.wait(timeout=1.0)
                except Exception:
                    pass
            for stream in (self._proc.stdin, self._proc.stdout):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            self._reader.join(timeout=0.5)


def _evaluate(cdp: _PipeCdp, session_id: str, expression: str) -> Any:
    result = cdp.send(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        },
        session_id=session_id,
    )
    if "exceptionDetails" in result:
        raise GoogleFlightsBrowserError(
            f"Google Flights page script failed: {result['exceptionDetails']}"
        )
    return result.get("result", {}).get("value")


class _PageRunner:
    def __init__(self, cdp: _PipeCdp, *, deadline: float) -> None:
        self._cdp = cdp
        self._deadline = deadline
        self._requests: dict[str, dict[str, Any]] = {}
        self._pending_rpc: set[str] = set()
        self._rpc_bodies: list[str] = []
        self._session_id: str | None = None
        self._result_count: int | None = None

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Google Flights Chrome request timed out.")
        return remaining

    def _process_events(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            method = event.get("method")
            params = event.get("params", {})
            if not isinstance(params, dict):
                continue
            if method == "Network.requestWillBeSent":
                request = params.get("request", {})
                url = str(request.get("url", ""))
                request_id = params.get("requestId")
                if not isinstance(request_id, str):
                    continue
                self._requests[request_id] = {
                    "url": url,
                    "type": params.get("type"),
                    "method": request.get("method"),
                }
                if "GetShoppingResults" in url:
                    self._pending_rpc.add(request_id)
            elif method == "Network.responseReceived":
                request_id = params.get("requestId")
                response = params.get("response", {})
                if not isinstance(request_id, str) or not isinstance(
                    response, dict
                ):
                    continue
                request = self._requests.setdefault(request_id, {})
                request["url"] = str(response.get("url", request.get("url", "")))
                request["status"] = response.get("status")
                request["type"] = params.get("type", request.get("type"))
            elif method == "Network.loadingFinished":
                request_id = params.get("requestId")
                if not isinstance(request_id, str):
                    continue
                self._pending_rpc.discard(request_id)
                request = self._requests.get(request_id, {})
                url = str(request.get("url", ""))
                if (
                    "GetShoppingResults" in url
                    and request.get("status") == 200
                ):
                    body = self._cdp.send(
                        "Network.getResponseBody",
                        {"requestId": request_id},
                        session_id=self._session_id,
                        timeout=self._remaining(),
                    )
                    text = body.get("body", "")
                    if body.get("base64Encoded"):
                        text = base64.b64decode(text).decode("utf-8")
                    if not isinstance(text, str) or not text:
                        raise GoogleFlightsBrowserError(
                            "Chrome returned an empty Google Flights RPC body."
                        )
                    self._rpc_bodies.append(text)
            elif method == "Network.loadingFailed":
                request_id = params.get("requestId")
                if isinstance(request_id, str):
                    self._pending_rpc.discard(request_id)

    def _drain_events(self, timeout: float = 0.15) -> None:
        self._process_events(self._cdp.take_events(timeout=timeout))

    def _state(self) -> dict[str, Any]:
        assert self._session_id is not None
        value = _evaluate(self._cdp, self._session_id, _STATE_JS)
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
        targets = self._cdp.send(
            "Target.getTargets", timeout=self._remaining()
        ).get("targetInfos", [])
        page = next(
            (
                target
                for target in targets
                if isinstance(target, dict) and target.get("type") == "page"
            ),
            None,
        )
        if page is None or not isinstance(page.get("targetId"), str):
            raise GoogleFlightsBrowserError(
                "Chrome did not expose a page target."
            )
        attached = self._cdp.send(
            "Target.attachToTarget",
            {"targetId": page["targetId"], "flatten": True},
            timeout=self._remaining(),
        )
        session_id = attached.get("sessionId")
        if not isinstance(session_id, str):
            raise GoogleFlightsBrowserError("Chrome did not attach to the page.")
        self._session_id = session_id
        version = self._cdp.send(
            "Browser.getVersion", timeout=self._remaining()
        )
        user_agent = _desktop_user_agent(str(version.get("product", "")))
        self._cdp.send(
            "Network.enable",
            {
                "maxTotalBufferSize": 200 * 1024 * 1024,
                "maxResourceBufferSize": 100 * 1024 * 1024,
            },
            session_id=session_id,
            timeout=self._remaining(),
        )
        for method in ("Page.enable", "Runtime.enable"):
            self._cdp.send(
                method, session_id=session_id, timeout=self._remaining()
            )
        self._cdp.send(
            "Network.setUserAgentOverride",
            {
                "userAgent": user_agent,
                "acceptLanguage": "zh-TW,zh;q=0.9,en;q=0.8",
            },
            session_id=session_id,
            timeout=self._remaining(),
        )
        try:
            self._cdp.send(
                "Emulation.setLocaleOverride",
                {"locale": "zh-TW"},
                session_id=session_id,
                timeout=self._remaining(),
            )
        except GoogleFlightsBrowserError:
            pass
        self._cdp.send(
            "Page.navigate",
            {"url": query.url()},
            session_id=session_id,
            timeout=self._remaining(),
        )

        started = time.monotonic()
        last_state: dict[str, Any] | None = None
        stable = 0
        clicks = 0
        clicked_signature: tuple[object, ...] | None = None
        more_wait_since: float | None = None
        while time.monotonic() < self._deadline:
            self._drain_events(0.15)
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
                self._drain_events(0.15)
                continue

            if found is not None:
                if has_button:
                    if self._pending_rpc:
                        self._drain_events(0.15)
                        continue
                    signature = (found, state.get("items", 0))
                    if clicked_signature != signature:
                        if clicks >= 6:
                            raise GoogleFlightsBrowserError(
                                "Google Flights still had more results after "
                                "repeated load-more clicks."
                            )
                        self._drain_events(0.05)
                        clicked = _evaluate(
                            self._cdp, session_id, _LOAD_MORE_JS
                        )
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
                    if self._pending_rpc:
                        self._drain_events(0.15)
                        continue
                    if state == last_state:
                        stable += 1
                    else:
                        stable = 1
                        last_state = state
                    if stable >= 2:
                        break
            elif nores:
                if self._pending_rpc:
                    self._drain_events(0.15)
                    continue
                if state == last_state:
                    stable += 1
                else:
                    stable = 1
                    last_state = state
                if stable >= 2:
                    break
            self._drain_events(0.15)
        else:
            raise GoogleFlightsBrowserError(
                "Google Flights Chrome request timed out."
            )

        # Make sure any final streamed RPC response has been collected.
        final_wait = time.monotonic() + min(2.0, self._remaining())
        while self._pending_rpc and time.monotonic() < final_wait:
            self._drain_events(0.1)
        if self._pending_rpc:
            raise GoogleFlightsBrowserError(
                "Google Flights RPC did not finish before completion."
            )
        if not self._rpc_bodies:
            state = self._state()
            if bool(state.get("nores")):
                return BrowserFetchResult(
                    rpc_responses=(), no_results=True, result_count=0
                )
            raise GoogleFlightsBrowserError(
                "Chrome did not receive any Google Flights RPC response."
            )
        return BrowserFetchResult(
            rpc_responses=tuple(self._rpc_bodies),
            result_count=self._result_count,
        )


def fetch_page_with_chrome(
    query: GoogleFlightsQuery,
    *,
    timeout_seconds: float = 30.0,
    chrome_path: str | None = None,
) -> BrowserFetchResult:
    deadline = time.monotonic() + max(0.05, timeout_seconds)
    executable = find_chrome_executable(chrome_path)
    profile_dir = tempfile.mkdtemp(prefix="travelbot-chrome-")
    cdp: _PipeCdp | None = None
    try:
        cdp = _PipeCdp(executable, profile_dir, deadline=deadline)
        runner = _PageRunner(cdp, deadline=deadline)
        return runner.run(query)
    except TimeoutError as error:
        raise GoogleFlightsBrowserError(
            "Google Flights Chrome request timed out."
        ) from error
    finally:
        if cdp is not None:
            cdp.close()
        shutil.rmtree(profile_dir, ignore_errors=True)
