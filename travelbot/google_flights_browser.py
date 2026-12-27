"""Headless-Chrome transport for Google Flights search pages.

Google's ``GetShoppingResults`` RPC requires a browser-signed
``x-goog-batchexecute-bgr`` header, so plain HTTP clients are rejected with
HTTP 200 payload-less ``ErrorResponse`` code 13.  This module drives a local
headless Chrome through the DevTools Protocol on a loopback port with a small
Python stdlib WebSocket client, loads the public search page with a desktop
Chrome user agent, clicks "查看更多航班" until the list is complete, and
captures the ``GetShoppingResults`` response bodies for the existing parser.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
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


def _encode_client_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return bytes(header) + masked


class _WebSocket:
    def __init__(self, url: str, *, deadline: float) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise GoogleFlightsBrowserError(
                "Invalid Chrome DevTools WebSocket URL."
            )
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self._deadline = deadline
        self._buffer = b""
        self._send_lock = threading.Lock()
        self._socket = socket.create_connection(
            (parsed.hostname, port), timeout=self._remaining()
        )
        self._socket.settimeout(self._remaining())
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._socket.sendall(request.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            try:
                chunk = self._socket.recv(4096)
            except socket.timeout as error:
                raise TimeoutError(
                    "Chrome DevTools WebSocket handshake timed out."
                ) from error
            if not chunk:
                raise GoogleFlightsBrowserError(
                    "Chrome DevTools WebSocket handshake failed."
                )
            response += chunk
        header, self._buffer = response.split(b"\r\n\r\n", 1)
        status_line = header.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status_line:
            raise GoogleFlightsBrowserError(
                f"Chrome DevTools WebSocket upgrade rejected: {status_line}"
            )
        self._socket.settimeout(None)

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Google Flights Chrome request timed out.")
        return remaining

    def _recv_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self._socket.recv(max(4096, size - len(self._buffer)))
            if not chunk:
                raise GoogleFlightsBrowserError(
                    "Chrome DevTools WebSocket closed unexpectedly."
                )
            self._buffer += chunk
        data = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return data

    def send_text(self, text: str) -> None:
        payload = _encode_client_frame(text.encode("utf-8"))
        with self._send_lock:
            self._socket.sendall(payload)

    def recv_text(self) -> str:
        fragments = bytearray()
        started = False
        while True:
            first, second = self._recv_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(length)
            if mask is not None:
                data = bytes(
                    byte ^ mask[index % 4] for index, byte in enumerate(data)
                )
            if opcode == 0x8:
                raise GoogleFlightsBrowserError(
                    "Chrome DevTools WebSocket closed."
                )
            if opcode == 0x9:
                with self._send_lock:
                    self._socket.sendall(_encode_client_frame(data, 0xA))
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                fragments = bytearray(data)
                started = True
                if fin:
                    return fragments.decode("utf-8")
            elif opcode == 0x0 and started:
                fragments.extend(data)
                if fin:
                    return fragments.decode("utf-8")

    def close(self) -> None:
        try:
            with self._send_lock:
                self._socket.sendall(_encode_client_frame(b"", 0x8))
        except Exception:
            pass
        try:
            self._socket.close()
        except Exception:
            pass


class _CdpConnection:
    def __init__(self, websocket_url: str, *, deadline: float) -> None:
        self._deadline = deadline
        self._websocket = _WebSocket(websocket_url, deadline=deadline)
        self._condition = threading.Condition()
        self._next_id = 0
        self._responses: dict[int, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while True:
                raw = self._websocket.recv_text()
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                with self._condition:
                    if "id" in message:
                        self._responses[message["id"]] = message
                    elif "method" in message:
                        self._events.append(message)
                    self._condition.notify_all()
        except Exception:
            pass
        finally:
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
        del session_id
        with self._condition:
            self._next_id += 1
            message_id = self._next_id
        message: dict[str, Any] = {"id": message_id, "method": method}
        if params:
            message["params"] = params
        try:
            self._websocket.send_text(json.dumps(message, separators=(",", ":")))
        except OSError as error:
            raise GoogleFlightsBrowserError(
                "Chrome closed the DevTools WebSocket before the command was sent."
            ) from error
        remaining = self._deadline - time.monotonic()
        if timeout is not None:
            remaining = min(remaining, timeout)
        if remaining <= 0:
            raise TimeoutError("Google Flights Chrome request timed out.")
        call_deadline = time.monotonic() + remaining
        with self._condition:
            while message_id not in self._responses:
                if self._closed:
                    raise GoogleFlightsBrowserError(
                        "Chrome closed the DevTools WebSocket unexpectedly."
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
        wait = min(
            max(0.0, timeout),
            max(0.0, self._deadline - time.monotonic()),
        )
        with self._condition:
            if not self._events and wait > 0:
                self._condition.wait(wait)
            events = self._events
            self._events = []
        return events

    def close(self) -> None:
        try:
            self._websocket.close()
        except Exception:
            pass
        self._reader.join(timeout=0.5)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_page_websocket(
    port: int, process: subprocess.Popen[bytes], *, deadline: float
) -> tuple[str, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    list_url = f"http://127.0.0.1:{port}/json/list"
    version_url = f"http://127.0.0.1:{port}/json/version"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise GoogleFlightsBrowserError(
                "Chrome exited before its DevTools endpoint was ready."
            )
        try:
            with opener.open(list_url, timeout=0.5) as response:
                targets = json.load(response)
            with opener.open(version_url, timeout=0.5) as response:
                version_data = json.load(response)
            if isinstance(targets, list) and isinstance(version_data, dict):
                page = next(
                    (
                        target
                        for target in targets
                        if isinstance(target, dict)
                        and target.get("type") == "page"
                        and isinstance(target.get("webSocketDebuggerUrl"), str)
                    ),
                    None,
                )
                if page is not None:
                    product = str(
                        version_data.get("Browser")
                        or version_data.get("User-Agent")
                        or ""
                    )
                    return str(page["webSocketDebuggerUrl"]), product
        except Exception:
            time.sleep(0.1)
    raise GoogleFlightsBrowserError(
        "Chrome DevTools endpoint did not become ready."
    )


def _evaluate(cdp: _CdpConnection, session_id: str, expression: str) -> Any:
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
    def __init__(
        self,
        cdp: _CdpConnection,
        *,
        deadline: float,
        product_version: str = "",
    ) -> None:
        self._cdp = cdp
        self._deadline = deadline
        self._product_version = product_version
        self._requests: dict[str, dict[str, Any]] = {}
        self._pending_rpc: set[str] = set()
        self._rpc_bodies: list[str] = []
        self._rpc_failures: list[str] = []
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
                if (
                    "GetShoppingResults" in str(request.get("url", ""))
                    and request.get("status") != 200
                ):
                    self._rpc_failures.append(
                        "Google Flights RPC returned HTTP "
                        f"{request.get('status')}."
                    )
            elif method == "Network.loadingFinished":
                request_id = params.get("requestId")
                if not isinstance(request_id, str):
                    continue
                self._pending_rpc.discard(request_id)
                request = self._requests.get(request_id, {})
                url = str(request.get("url", ""))
                if "GetShoppingResults" in url and request.get("status") == 200:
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
                error_text = str(params.get("errorText", ""))
                if isinstance(request_id, str):
                    self._pending_rpc.discard(request_id)
                    request = self._requests.get(request_id, {})
                    url = str(request.get("url", ""))
                    if (
                        "GetShoppingResults" in url
                        and "ERR_ABORTED" not in error_text
                    ):
                        self._rpc_failures.append(
                            "Google Flights RPC failed: "
                            f"{error_text or 'network error'}."
                        )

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
        session_id = "page"
        self._session_id = session_id
        user_agent = _desktop_user_agent(self._product_version)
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
        if self._rpc_failures:
            raise GoogleFlightsBrowserError(self._rpc_failures[0])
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
    port = _free_port()
    process: subprocess.Popen[bytes] | None = None
    cdp: _CdpConnection | None = None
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
                f"無法啟動 Google Chrome：{error}"
            ) from error
        ws_url, version_product = _wait_for_page_websocket(
            port, process, deadline=deadline
        )
        cdp = _CdpConnection(ws_url, deadline=deadline)
        return _PageRunner(
            cdp, deadline=deadline, product_version=version_product
        ).run(query)
    except TimeoutError as error:
        raise GoogleFlightsBrowserError(
            "Google Flights Chrome request timed out."
        ) from error
    finally:
        if cdp is not None:
            cdp.close()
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
