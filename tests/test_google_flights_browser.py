"""Unit tests for the headless Chrome CDP Google Flights transport."""

from __future__ import annotations

import json
import os
import queue
import stat
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from travelbot.google_flights_browser import (
    BrowserFetchResult,
    GoogleFlightsBrowserError,
    _CdpConnection,
    _LOAD_MORE_JS,
    _PageRunner,
    _STATE_JS,
    _desktop_user_agent,
    _encode_client_frame,
    fetch_page_with_chrome,
    find_chrome_executable,
)
from travelbot.google_flights_provider import build_query
from travelbot.models import SearchCriteria


def make_state(
    *,
    found: int | None = None,
    nores: bool = False,
    has_button: bool = False,
    url: str = "https://www.google.com/travel/flights/search?tfs=x",
    title: str = "臺北市到羅馬 | Google 航班/機票",
    text_head: str = "搜尋結果",
) -> dict[str, object]:
    return {
        "title": title,
        "url": url,
        "found": found,
        "nores": nores,
        "hasButton": has_button,
        "textHead": text_head,
    }


def rpc_events(
    request_id: str,
    *,
    status: int = 200,
    include_finished: bool = True,
    include_failed: bool = False,
) -> list[dict[str, object]]:
    url = "https://www.google.com/x/GetShoppingResults?f.sid=1"
    events: list[dict[str, object]] = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": request_id,
                "type": "Fetch",
                "request": {"url": url, "method": "POST"},
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": request_id,
                "type": "Fetch",
                "response": {"url": url, "status": status},
            },
        },
    ]
    if include_failed:
        events.append(
            {
                "method": "Network.loadingFailed",
                "params": {"requestId": request_id, "errorText": "ERR_ABORTED"},
            }
        )
    elif include_finished:
        events.append(
            {
                "method": "Network.loadingFinished",
                "params": {"requestId": request_id},
            }
        )
    return events


class FakeCdp:
    def __init__(
        self,
        *,
        state_fn,
        on_click=None,
        bodies: dict[str, object] | None = None,
    ) -> None:
        self.events: list[dict[str, object]] = []
        self.sent: list[tuple[str, dict | None, str | None]] = []
        self._state_fn = state_fn
        self._on_click = on_click
        self._bodies = bodies or {}
        self.clicks = 0

    def send(
        self,
        method: str,
        params: dict | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict:
        self.sent.append((method, params, session_id))
        if method == "Runtime.evaluate":
            expression = (params or {}).get("expression")
            if expression == _STATE_JS:
                return {"result": {"value": self._state_fn(self)}}
            if expression == _LOAD_MORE_JS:
                self.clicks += 1
                if self._on_click is not None:
                    self._on_click(self)
                return {"result": {"value": True}}
            return {"result": {"value": None}}
        if method == "Network.getResponseBody":
            request_id = (params or {}).get("requestId")
            body = self._bodies.get(str(request_id))
            if isinstance(body, Exception):
                raise body
            return {"body": body or "", "base64Encoded": False}
        return {}

    def take_events(self, timeout: float = 0.0) -> list[dict[str, object]]:
        events = self.events
        self.events = []
        return events


class PageRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.query = build_query(
            SearchCriteria(
                origin="TPE",
                destination="FCO",
                date_start=date(2027, 7, 5),
                date_end=date(2027, 7, 15),
                airlines=(),
            ),
            date(2027, 7, 5),
            date(2027, 7, 15),
            max_stops=1,
        )

    def test_AC1_AC3_clicks_load_more_and_collects_all_rpc_bodies(self) -> None:
        def on_click(cdp: FakeCdp) -> None:
            cdp.events.extend(rpc_events("r2"))

        def state_fn(cdp: FakeCdp):
            if cdp.clicks == 0:
                return make_state(found=10, has_button=True, text_head="initial")
            return make_state(found=46, has_button=False, text_head="final")

        cdp = FakeCdp(
            state_fn=state_fn,
            on_click=on_click,
            bodies={"r1": "body-initial", "r2": "body-loadmore"},
        )
        cdp.events.extend(rpc_events("r1"))
        runner = _PageRunner(
            cdp,
            deadline=time.monotonic() + 5.0,
            product_version="Chrome/159.0.8154.113",
        )
        result = runner.run(self.query)
        self.assertEqual(
            result, BrowserFetchResult(rpc_responses=("body-initial", "body-loadmore"))
        )
        self.assertEqual(cdp.clicks, 1)
        methods = [method for method, _, _ in cdp.sent]
        self.assertIn("Network.setUserAgentOverride", methods)
        ua = next(
            params
            for method, params, _ in cdp.sent
            if method == "Network.setUserAgentOverride"
        )
        self.assertIn("Chrome/159.0.0.0", ua["userAgent"])
        self.assertNotIn("HeadlessChrome", ua["userAgent"])
        navigate = next(
            params
            for method, params, _ in cdp.sent
            if method == "Page.navigate"
        )
        self.assertEqual(navigate["url"], self.query.url())
        body_calls = [
            params["requestId"]
            for method, params, session_id in cdp.sent
            if method == "Network.getResponseBody"
        ]
        self.assertEqual(body_calls, ["r1", "r2"])

    def test_AC3_multiple_load_more_clicks_until_button_disappears(self) -> None:
        def on_click(cdp: FakeCdp) -> None:
            if cdp.clicks == 1:
                cdp.events.extend(rpc_events("r2"))
            elif cdp.clicks == 2:
                cdp.events.extend(rpc_events("r3"))

        def state_fn(cdp: FakeCdp):
            if cdp.clicks == 0:
                return make_state(found=10, has_button=True, text_head="one")
            if cdp.clicks == 1:
                return make_state(found=20, has_button=True, text_head="two")
            return make_state(found=30, has_button=False, text_head="three")

        cdp = FakeCdp(
            state_fn=state_fn,
            on_click=on_click,
            bodies={"r1": "b1", "r2": "b2", "r3": "b3"},
        )
        cdp.events.extend(rpc_events("r1"))
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        result = runner.run(self.query)
        self.assertEqual(result.rpc_responses, ("b1", "b2", "b3"))
        self.assertEqual(cdp.clicks, 2)

    def test_AC3_load_more_click_cap_raises_incomplete_error(self) -> None:
        def on_click(cdp: FakeCdp) -> None:
            cdp.events.extend(rpc_events(f"r{cdp.clicks + 1}"))

        def state_fn(cdp: FakeCdp):
            return make_state(
                found=10 + cdp.clicks,
                has_button=True,
                text_head=f"state-{cdp.clicks}",
            )

        cdp = FakeCdp(
            state_fn=state_fn,
            on_click=on_click,
            bodies={f"r{i}": f"b{i}" for i in range(1, 8)},
        )
        cdp.events.extend(rpc_events("r1"))
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("more results", str(raised.exception))
        self.assertEqual(cdp.clicks, 6)

    def test_AC7_normal_no_results_page_returns_no_results(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(
                nores=True,
                text_head="找不到任何結果。",
            )
        )
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        result = runner.run(self.query)
        self.assertEqual(result, BrowserFetchResult(rpc_responses=(), no_results=True))

    def test_AC7_challenge_and_sorry_pages_raise_error(self) -> None:
        cases = (
            make_state(
                url="https://www.google.com/sorry/index?continue=x",
                title="",
                text_head="驗證",
            ),
            make_state(title="", text_head="Verifying..."),
            make_state(title="", text_head="系統偵測到您的電腦網路送出的流量有異常情況"),
        )
        for state in cases:
            with self.subTest(state=state):
                cdp = FakeCdp(state_fn=lambda _, s=state: s)
                runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
                with self.assertRaises(GoogleFlightsBrowserError):
                    runner.run(self.query)

    def test_AC7_landing_page_raises_error_not_no_results(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(
                title="搜尋全球便宜航班並預訂機票",
                found=None,
                nores=False,
                text_head="搜尋全球便宜航班並預訂機票",
            )
        )
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("landing page", str(raised.exception))

    def test_AC8_aborted_prefetch_is_ignored_and_final_body_used(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(found=5, has_button=False),
            bodies={"r2": "final-body"},
        )
        cdp.events.extend(
            rpc_events("r1", include_finished=False, include_failed=True)
        )
        cdp.events.extend(rpc_events("r2"))
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        result = runner.run(self.query)
        self.assertEqual(result.rpc_responses, ("final-body",))

    def test_AC8_body_retrieval_failure_raises_error(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(found=5, has_button=False),
            bodies={"r1": GoogleFlightsBrowserError("no body")},
        )
        cdp.events.extend(rpc_events("r1"))
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError):
            runner.run(self.query)

    def test_AC8_results_without_any_rpc_body_raises_error(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(found=5, has_button=False),
        )
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError):
            runner.run(self.query)


    def test_AC8_non_200_rpc_response_raises_error(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(found=46, has_button=False),
            bodies={"r1": "initial-body"},
        )
        cdp.events.extend(rpc_events("r1"))
        cdp.events.extend(rpc_events("r2", status=500))
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("HTTP 500", str(raised.exception))

    def test_AC8_non_aborted_rpc_failure_raises_error(self) -> None:
        cdp = FakeCdp(
            state_fn=lambda _: make_state(found=46, has_button=False),
            bodies={"r1": "initial-body"},
        )
        cdp.events.extend(rpc_events("r1"))
        cdp.events.extend(
            [
                {
                    "method": "Network.requestWillBeSent",
                    "params": {
                        "requestId": "r2",
                        "type": "Fetch",
                        "request": {
                            "url": "https://www.google.com/x/GetShoppingResults?f.sid=2",
                            "method": "POST",
                        },
                    },
                },
                {
                    "method": "Network.loadingFailed",
                    "params": {
                        "requestId": "r2",
                        "errorText": "net::ERR_CONNECTION_REFUSED",
                    },
                },
            ]
        )
        runner = _PageRunner(cdp, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("ERR_CONNECTION_REFUSED", str(raised.exception))


class ChromeLaunchAndPipeTests(unittest.TestCase):
    def test_find_chrome_executable_override_env_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "fake-chrome"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            self.assertEqual(find_chrome_executable(str(script)), str(script))
            with patch.dict(
                os.environ, {"TRAVEL_BOT_CHROME_PATH": str(script)}
            ):
                self.assertEqual(find_chrome_executable(), str(script))
        with patch(
            "travelbot.google_flights_browser._CHROME_CANDIDATES", ()
        ), patch(
            "travelbot.google_flights_browser.shutil.which", return_value=None
        ), patch.dict(os.environ, {"TRAVEL_BOT_CHROME_PATH": ""}):
            with self.assertRaises(GoogleFlightsBrowserError):
                find_chrome_executable()

    def test_desktop_user_agent(self) -> None:
        self.assertEqual(
            _desktop_user_agent("HeadlessChrome/159.0.8154.113"),
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/159.0.0.0 Safari/537.36",
        )
        self.assertIn("Chrome/120.0.0.0", _desktop_user_agent(""))

    def test_cdp_connection_handles_commands_and_events(self) -> None:
        class FakeWebSocket:
            def __init__(self, url: str, *, deadline: float) -> None:
                self.url = url
                self.incoming: queue.Queue[str | None] = queue.Queue()
                self.sent: list[dict] = []
                self.closed = False

            def send_text(self, text: str) -> None:
                message = json.loads(text)
                self.sent.append(message)
                if message.get("method") == "Test.command":
                    self.incoming.put(
                        json.dumps(
                            {"method": "Test.event", "params": {"x": 1}}
                        )
                    )
                    self.incoming.put(
                        json.dumps(
                            {
                                "id": message["id"],
                                "result": {
                                    "ok": True,
                                    "params": message.get("params"),
                                },
                            }
                        )
                    )
                else:
                    self.incoming.put(
                        json.dumps({"id": message["id"], "result": {}})
                    )

            def recv_text(self) -> str:
                item = self.incoming.get()
                if item is None:
                    raise GoogleFlightsBrowserError("closed")
                return item

            def close(self) -> None:
                self.closed = True
                self.incoming.put(None)

        with patch(
            "travelbot.google_flights_browser._WebSocket", FakeWebSocket
        ):
            connection = _CdpConnection(
                "ws://fake/devtools/page/1",
                deadline=time.monotonic() + 5.0,
            )
            try:
                result = connection.send("Test.command", {"x": 1})
                self.assertEqual(result, {"ok": True, "params": {"x": 1}})
                self.assertEqual(
                    connection.take_events(0.5),
                    [{"method": "Test.event", "params": {"x": 1}}],
                )
            finally:
                connection.close()

    def test_encode_client_frame_masks_payload_and_length(self) -> None:
        frame = _encode_client_frame(b"abc", 0x1)
        self.assertEqual(frame[0], 0x81)
        self.assertTrue(frame[1] & 0x80)
        self.assertEqual(frame[1] & 0x7F, 3)
        self.assertEqual(len(frame), 2 + 4 + 3)
        large = _encode_client_frame(b"x" * 130, 0x2)
        self.assertEqual(large[0], 0x82)
        self.assertEqual(large[1] & 0x7F, 126)
        self.assertEqual(int.from_bytes(large[2:4], "big"), 130)

    def test_fetch_page_with_chrome_cleans_up_on_transport_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "profile"
            profile.mkdir()
            closed: list[bool] = []

            class FakeProcess:
                pid = 999999

                def poll(self):
                    return None

                def wait(self, timeout=None):
                    return 0

            class FakeConnection:
                def __init__(self, *args, **kwargs) -> None:
                    pass

                def close(self) -> None:
                    closed.append(True)

            class FakeRunner:
                def __init__(self, *args, **kwargs) -> None:
                    pass

                def run(self, query):
                    raise GoogleFlightsBrowserError("boom")

            with patch(
                "travelbot.google_flights_browser.find_chrome_executable",
                return_value="/fake/chrome",
            ), patch(
                "travelbot.google_flights_browser.tempfile.mkdtemp",
                return_value=str(profile),
            ), patch(
                "travelbot.google_flights_browser.subprocess.Popen",
                return_value=FakeProcess(),
            ), patch(
                "travelbot.google_flights_browser._wait_for_page_websocket",
                return_value=("ws://fake", "Chrome/159.0.8154.113"),
            ), patch(
                "travelbot.google_flights_browser._CdpConnection",
                FakeConnection,
            ), patch(
                "travelbot.google_flights_browser._PageRunner", FakeRunner
            ), patch(
                "travelbot.google_flights_browser.os.killpg"
            ):
                with self.assertRaises(GoogleFlightsBrowserError):
                    fetch_page_with_chrome(self.query_for_test(), timeout_seconds=1.0)
            self.assertEqual(closed, [True])
            self.assertFalse(profile.exists())

    def test_fetch_page_with_chrome_converts_timeout_and_cleans_up(self) -> None:
        class FakeProcess:
            pid = 999999

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        class TimeoutConnection:
            def close(self) -> None:
                pass

        class TimeoutRunner:
            def run(self, query):
                raise TimeoutError("expired")

        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "profile"
            profile.mkdir()
            with patch(
                "travelbot.google_flights_browser.find_chrome_executable",
                return_value="/fake/chrome",
            ), patch(
                "travelbot.google_flights_browser.tempfile.mkdtemp",
                return_value=str(profile),
            ), patch(
                "travelbot.google_flights_browser.subprocess.Popen",
                return_value=FakeProcess(),
            ), patch(
                "travelbot.google_flights_browser._wait_for_page_websocket",
                return_value=("ws://fake", "Chrome/159.0.8154.113"),
            ), patch(
                "travelbot.google_flights_browser._CdpConnection",
                return_value=TimeoutConnection(),
            ), patch(
                "travelbot.google_flights_browser._PageRunner",
                return_value=TimeoutRunner(),
            ), patch(
                "travelbot.google_flights_browser.os.killpg"
            ):
                with self.assertRaises(GoogleFlightsBrowserError) as raised:
                    fetch_page_with_chrome(self.query_for_test(), timeout_seconds=1.0)
            self.assertIn("timed out", str(raised.exception))
            self.assertFalse(profile.exists())

    @staticmethod
    def query_for_test():
        return build_query(
            SearchCriteria(
                origin="TPE",
                destination="FCO",
                date_start=date(2027, 7, 5),
                date_end=date(2027, 7, 15),
                airlines=(),
            ),
            date(2027, 7, 5),
            date(2027, 7, 15),
            max_stops=1,
        )


if __name__ == "__main__":
    unittest.main()
