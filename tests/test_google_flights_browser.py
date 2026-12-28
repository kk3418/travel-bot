"""Unit tests for the Playwright-controlled Google Flights browser transport."""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import patch

from travelbot.google_flights_browser import (
    BrowserFetchResult,
    GoogleFlightsBrowserError,
    SignedSignature,
    _BrowserDeadlineWatchdog,
    _LOAD_MORE_JS,
    _OFFLINE_SIGN_JS,
    _PageRunner,
    _PlaywrightPageAdapter,
    _STATE_JS,
    _desktop_user_agent,
    _raw_browser_session,
    fetch_page_with_browser,
    fetch_page_with_chrome,
    find_chrome_executable,
    sign_freqs_with_browser,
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


class FakePageAdapter:
    def __init__(
        self,
        *,
        state_fn,
        on_click=None,
        events: list[tuple[str, str]] | None = None,
        pending: bool = False,
    ) -> None:
        self.events = list(events or [])
        self.pending = pending
        self.clicks = 0
        self.navigated: list[str] = []
        self._state_fn = state_fn
        self._on_click = on_click

    def navigate(self, url: str) -> None:
        self.navigated.append(url)

    def has_pending(self) -> bool:
        return self.pending

    def poll(self, timeout: float) -> list[tuple[str, str]]:
        del timeout
        events = self.events
        self.events = []
        return events

    def state(self):
        return self._state_fn(self)

    def click_load_more(self) -> bool:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click(self)
        return True


class PageRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.query = query_for_test()

    def test_AC4_AC5_clicks_load_more_and_collects_all_rpc_bodies(self) -> None:
        def on_click(adapter: FakePageAdapter) -> None:
            adapter.events.append(("body", "body-loadmore"))

        def state_fn(adapter: FakePageAdapter):
            if adapter.clicks == 0:
                return make_state(found=10, has_button=True, text_head="initial")
            return make_state(found=46, has_button=False, text_head="final")

        adapter = FakePageAdapter(
            state_fn=state_fn,
            on_click=on_click,
            events=[("body", "body-initial")],
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        result = runner.run(self.query)
        self.assertEqual(
            result,
            BrowserFetchResult(rpc_responses=("body-initial", "body-loadmore")),
        )
        self.assertEqual(adapter.clicks, 1)
        self.assertEqual(adapter.navigated, [self.query.url()])

    def test_AC4_AC5_multiple_load_more_clicks_until_button_disappears(self) -> None:
        def on_click(adapter: FakePageAdapter) -> None:
            if adapter.clicks == 1:
                adapter.events.append(("body", "b2"))
            elif adapter.clicks == 2:
                adapter.events.append(("body", "b3"))

        def state_fn(adapter: FakePageAdapter):
            if adapter.clicks == 0:
                return make_state(found=10, has_button=True, text_head="one")
            if adapter.clicks == 1:
                return make_state(found=20, has_button=True, text_head="two")
            return make_state(found=30, has_button=False, text_head="three")

        adapter = FakePageAdapter(
            state_fn=state_fn,
            on_click=on_click,
            events=[("body", "b1")],
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        result = runner.run(self.query)
        self.assertEqual(result.rpc_responses, ("b1", "b2", "b3"))
        self.assertEqual(adapter.clicks, 2)

    def test_AC5_load_more_click_cap_raises_incomplete_error(self) -> None:
        def on_click(adapter: FakePageAdapter) -> None:
            adapter.events.append(("body", f"b{adapter.clicks + 1}"))

        def state_fn(adapter: FakePageAdapter):
            return make_state(
                found=10 + adapter.clicks,
                has_button=True,
                text_head=f"state-{adapter.clicks}",
            )

        adapter = FakePageAdapter(
            state_fn=state_fn,
            on_click=on_click,
            events=[("body", "b1")],
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("more results", str(raised.exception))
        self.assertEqual(adapter.clicks, 6)

    def test_AC3_normal_no_results_page_returns_no_results(self) -> None:
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(
                nores=True,
                text_head="找不到任何結果。",
            )
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        result = runner.run(self.query)
        self.assertEqual(result, BrowserFetchResult(rpc_responses=(), no_results=True))

    def test_AC3_challenge_and_sorry_pages_raise_error(self) -> None:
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
                adapter = FakePageAdapter(state_fn=lambda _, s=state: s)
                runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
                with self.assertRaises(GoogleFlightsBrowserError):
                    runner.run(self.query)

    def test_AC3_landing_page_raises_error_not_no_results(self) -> None:
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(
                title="搜尋全球便宜航班並預訂機票",
                found=None,
                nores=False,
                text_head="搜尋全球便宜航班並預訂機票",
            )
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("landing page", str(raised.exception))

    def test_AC7_results_without_any_rpc_body_raises_error(self) -> None:
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(found=5, has_button=False)
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError):
            runner.run(self.query)

    def test_AC7_non_200_rpc_response_raises_error(self) -> None:
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(found=46, has_button=False),
            events=[
                ("body", "initial-body"),
                ("failure", "Google Flights RPC returned HTTP 500."),
            ],
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("HTTP 500", str(raised.exception))

    def test_AC7_non_aborted_rpc_failure_raises_error(self) -> None:
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(found=46, has_button=False),
            events=[
                ("body", "initial-body"),
                (
                    "failure",
                    "Google Flights RPC failed: net::ERR_CONNECTION_REFUSED.",
                ),
            ],
        )
        runner = _PageRunner(adapter, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("ERR_CONNECTION_REFUSED", str(raised.exception))

    def test_AC4_waits_for_pending_rpc_before_clicking_load_more(self) -> None:
        def state_fn(adapter: FakePageAdapter):
            if adapter.clicks == 0:
                return make_state(found=10, has_button=True, text_head="initial")
            return make_state(found=20, has_button=False, text_head="final")

        adapter = FakePageAdapter(state_fn=state_fn, pending=True)
        runner = _PageRunner(adapter, deadline=time.monotonic() + 0.05)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            runner.run(self.query)
        self.assertIn("timed out", str(raised.exception))
        self.assertEqual(adapter.clicks, 0)


class FakeResponse:
    def __init__(
        self,
        *,
        url: str = "https://www.google.com/x/GetShoppingResults?f.sid=1",
        status: int | None = 200,
        body: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self.url = url
        self.status = status
        self._body = body
        self._error = error

    def text(self) -> str:
        if self._error is not None:
            raise self._error
        return self._body if self._body is not None else ""


class FakeRequest:
    def __init__(
        self,
        url: str = "https://www.google.com/x/GetShoppingResults?f.sid=1",
        failure: str | None = None,
    ) -> None:
        self.url = url
        self.failure = failure


class FakePlaywrightPage:
    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}
        self.waited: list[int] = []
        self.evaluated: list[tuple[str, object]] = []
        self.goto_calls: list[tuple[str, str, int]] = []
        self.state: dict[str, object] = {}
        self.click_result = True
        self.goto_error: Exception | None = None

    def on(self, event: str, handler) -> None:
        self.handlers[event] = handler

    def emit(self, event: str, value) -> None:
        handler = self.handlers.get(event)
        if handler is not None:
            handler(value)

    def wait_for_timeout(self, timeout: int) -> None:
        self.waited.append(timeout)

    def set_default_timeout(self, timeout: int) -> None:
        self.default_timeout = timeout

    def evaluate(self, expression: str, arg=None):
        self.evaluated.append((expression, arg))
        if expression == _STATE_JS:
            return self.state
        if expression == _LOAD_MORE_JS:
            return self.click_result
        if expression == _OFFLINE_SIGN_JS:
            return None
        return None

    def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.goto_calls.append((url, wait_until, timeout))
        if self.goto_error is not None:
            raise self.goto_error

    def route(self, pattern: str, handler) -> None:
        self.route_handler = handler
        self.route_pattern = pattern


class PlaywrightPageAdapterTests(unittest.TestCase):
    def test_AC4_AC5_response_event_body_and_pending_tracking(self) -> None:
        page = FakePlaywrightPage()
        adapter = _PlaywrightPageAdapter(page, deadline=time.monotonic() + 5.0)
        request = FakeRequest()
        page.emit("request", request)
        self.assertTrue(adapter.has_pending())
        page.emit("response", FakeResponse(body="rpc-body"))
        page.emit("requestfinished", request)
        self.assertFalse(adapter.has_pending())
        self.assertEqual(adapter.poll(0.15), [("body", "rpc-body")])
        self.assertEqual(page.waited, [150])

    def test_AC7_non_200_response_is_failure(self) -> None:
        page = FakePlaywrightPage()
        adapter = _PlaywrightPageAdapter(page, deadline=time.monotonic() + 5.0)
        page.emit("response", FakeResponse(status=500))
        self.assertEqual(
            adapter.poll(0),
            [("failure", "Google Flights RPC returned HTTP 500.")],
        )

    def test_AC7_aborted_prefetch_is_ignored_and_final_body_used(self) -> None:
        page = FakePlaywrightPage()
        adapter = _PlaywrightPageAdapter(page, deadline=time.monotonic() + 5.0)
        aborted = FakeRequest(url="https://www.google.com/x/GetShoppingResults?f.sid=1")
        page.emit("request", aborted)
        page.emit("response", FakeResponse(url=aborted.url, body="aborted"))
        page.emit("requestfailed", FakeRequest(url=aborted.url, failure="net::ERR_ABORTED"))
        page.emit("request", FakeRequest(url="https://www.google.com/x/GetShoppingResults?f.sid=2"))
        page.emit("response", FakeResponse(url="https://www.google.com/x/GetShoppingResults?f.sid=2", body="final-body"))
        self.assertEqual(adapter.poll(0), [("body", "final-body")])

    def test_AC7_non_aborted_failure_is_reported(self) -> None:
        page = FakePlaywrightPage()
        adapter = _PlaywrightPageAdapter(page, deadline=time.monotonic() + 5.0)
        page.emit(
            "requestfailed",
            FakeRequest(failure="net::ERR_CONNECTION_REFUSED"),
        )
        events = adapter.poll(0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "failure")
        self.assertIn("ERR_CONNECTION_REFUSED", events[0][1])

    def test_AC7_response_body_failure_and_empty_body_raise(self) -> None:
        for response in (
            FakeResponse(error=RuntimeError("no body")),
            FakeResponse(body=""),
        ):
            with self.subTest(response=response):
                page = FakePlaywrightPage()
                adapter = _PlaywrightPageAdapter(
                    page, deadline=time.monotonic() + 5.0
                )
                page.emit("response", response)
                with self.assertRaises(GoogleFlightsBrowserError):
                    adapter.poll(0)

    def test_state_click_and_navigation_delegate(self) -> None:
        page = FakePlaywrightPage()
        page.state = {"found": 3}
        page.click_result = True
        adapter = _PlaywrightPageAdapter(page, deadline=time.monotonic() + 5.0)
        self.assertEqual(adapter.state(), {"found": 3})
        self.assertTrue(adapter.click_load_more())
        adapter.navigate("https://www.google.com/travel/flights/search?tfs=x")
        self.assertEqual(
            page.goto_calls[0][0],
            "https://www.google.com/travel/flights/search?tfs=x",
        )
        self.assertEqual(page.goto_calls[0][1], "domcontentloaded")

    def test_navigation_error_is_wrapped(self) -> None:
        page = FakePlaywrightPage()
        page.goto_error = RuntimeError("navigation failed")
        adapter = _PlaywrightPageAdapter(page, deadline=time.monotonic() + 5.0)
        with self.assertRaises(GoogleFlightsBrowserError) as raised:
            adapter.navigate("https://www.google.com/travel/flights/search")
        self.assertIn("navigation failed", str(raised.exception))


class BrowserExecutableTests(unittest.TestCase):
    def test_find_chrome_executable_override_env_playwright_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "fake-chrome"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            self.assertEqual(find_chrome_executable(str(script)), str(script))
            with patch.dict(
                os.environ, {"TRAVEL_BOT_CHROME_PATH": str(script)}
            ), patch(
                "travelbot.google_flights_browser._playwright_executable_path",
                return_value=None,
            ):
                self.assertEqual(find_chrome_executable(), str(script))
            with patch.dict(os.environ, {"TRAVEL_BOT_CHROME_PATH": ""}), patch(
                "travelbot.google_flights_browser._playwright_executable_path",
                return_value=str(script),
            ), patch(
                "travelbot.google_flights_browser._CHROME_CANDIDATES", ()
            ), patch(
                "travelbot.google_flights_browser.shutil.which", return_value=None
            ):
                self.assertEqual(find_chrome_executable(), str(script))
        with patch(
            "travelbot.google_flights_browser._CHROME_CANDIDATES", ()
        ), patch(
            "travelbot.google_flights_browser._playwright_executable_path",
            return_value=None,
        ), patch(
            "travelbot.google_flights_browser.shutil.which", return_value=None
        ), patch.dict(os.environ, {"TRAVEL_BOT_CHROME_PATH": ""}):
            with self.assertRaises(GoogleFlightsBrowserError) as raised:
                find_chrome_executable()
        self.assertIn("playwright install chromium", str(raised.exception))

    def test_desktop_user_agent(self) -> None:
        self.assertEqual(
            _desktop_user_agent("HeadlessChrome/159.0.8154.113"),
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/159.0.0.0 Safari/537.36",
        )
        self.assertIn("Chrome/120.0.0.0", _desktop_user_agent(""))

    def test_override_skips_playwright_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "fake-chrome"
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            with patch(
                "travelbot.google_flights_browser._playwright_executable_path",
                side_effect=AssertionError("must not resolve Playwright"),
            ):
                self.assertEqual(
                    find_chrome_executable(str(script)), str(script)
                )

    def test_playwright_path_cache_skips_none_and_reuses_success(self) -> None:
        from travelbot.google_flights_browser import (
            _PLAYWRIGHT_EXECUTABLE_CACHE,
            _discover_playwright_executable_path,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "fake-chromium"
            starts = [0]

            class FakePlaywright:
                chromium = types.SimpleNamespace(executable_path=str(script))

            class FakeContextManager:
                def __enter__(self):
                    starts[0] += 1
                    return FakePlaywright()

                def __exit__(self, *args):
                    return False

            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = lambda: FakeContextManager()
            _PLAYWRIGHT_EXECUTABLE_CACHE.pop("", None)
            try:
                with patch.dict(sys.modules, {"playwright.sync_api": fake_module}):
                    self.assertIsNone(_discover_playwright_executable_path(None))
                    self.assertEqual(starts[0], 1)
                    self.assertNotIn("", _PLAYWRIGHT_EXECUTABLE_CACHE)
                    script.write_text("#!/bin/sh\nexit 0\n")
                    script.chmod(script.stat().st_mode | stat.S_IXUSR)
                    self.assertEqual(
                        _discover_playwright_executable_path(None),
                        str(script),
                    )
                    self.assertEqual(starts[0], 2)
                    self.assertEqual(
                        _discover_playwright_executable_path(None),
                        str(script),
                    )
                    self.assertEqual(starts[0], 2)
            finally:
                _PLAYWRIGHT_EXECUTABLE_CACHE.pop("", None)


class WatchdogAndDeadlineTests(unittest.TestCase):
    def test_watchdog_kills_process_group_at_deadline(self) -> None:
        class FakeProcess:
            pid = 424242

        killed = threading.Event()

        def killpg(pid: int, sig: int) -> None:
            self.assertEqual(pid, 424242)
            self.assertEqual(sig, 9)
            killed.set()

        watchdog = _BrowserDeadlineWatchdog(
            FakeProcess(), deadline=time.monotonic() + 0.05
        )
        with patch(
            "travelbot.google_flights_browser.os.killpg",
            side_effect=killpg,
        ) as killpg_mock:
            watchdog.start()
            self.assertTrue(killed.wait(1.0))
            watchdog.stop()
        self.assertTrue(watchdog.timed_out)
        killpg_mock.assert_called_once()

    def test_watchdog_stops_without_killing_before_deadline(self) -> None:
        class FakeProcess:
            pid = 424242

        watchdog = _BrowserDeadlineWatchdog(
            FakeProcess(), deadline=time.monotonic() + 5.0
        )
        with patch(
            "travelbot.google_flights_browser.os.killpg"
        ) as killpg_mock:
            watchdog.start()
            watchdog.stop()
        self.assertFalse(watchdog.timed_out)
        killpg_mock.assert_not_called()

    def test_adapter_checks_deadline_before_and_after_playwright_calls(self) -> None:
        page = FakePlaywrightPage()
        adapter = _PlaywrightPageAdapter(
            page, deadline=time.monotonic() - 0.001
        )
        with self.assertRaises(TimeoutError):
            adapter.poll(0)
        with self.assertRaises(TimeoutError):
            adapter.state()
        with self.assertRaises(TimeoutError):
            adapter.click_load_more()
        with self.assertRaises(TimeoutError):
            adapter.navigate("https://www.google.com/travel/flights/search")
        self.assertEqual(page.goto_calls, [])

    def test_adapter_raises_timeout_if_response_body_pushes_past_deadline(self) -> None:
        page = FakePlaywrightPage()
        now = [100.0]

        class SlowResponse(FakeResponse):
            def text(self) -> str:
                now[0] += 10.0
                return "late-body"

        adapter = _PlaywrightPageAdapter(
            page, deadline=now[0] + 1.0
        )
        # Adapter uses time.monotonic; patch it for a deterministic check.
        with patch(
            "travelbot.google_flights_browser.time.monotonic",
            side_effect=lambda: now[0],
        ):
            page.emit("response", SlowResponse(body="late-body"))
            with self.assertRaises(TimeoutError):
                adapter.poll(0)

    def test_raw_browser_session_watchdog_unblocks_hanging_call_and_cleans_up(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "profile"
            profile.mkdir()
            blocked = threading.Event()
            signals: list[int] = []

            class FakeProcess:
                pid = 999999

                def poll(self):
                    return None

                def wait(self, timeout=None):
                    return 0

                def kill(self):
                    blocked.set()

            class FakeBrowser:
                def close(self) -> None:
                    pass

            fake_browser = FakeBrowser()

            class FakePlaywright:
                chromium = types.SimpleNamespace(
                    connect_over_cdp=lambda ws_url, timeout: fake_browser
                )

            class FakeContextManager:
                def __enter__(self):
                    return FakePlaywright()

                def __exit__(self, *args):
                    return False

            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = lambda: FakeContextManager()

            def killpg(pid: int, sig: int) -> None:
                signals.append(sig)
                if sig == signal.SIGKILL:
                    blocked.set()

            with patch(
                "travelbot.google_flights_browser.tempfile.mkdtemp",
                return_value=str(profile),
            ), patch(
                "travelbot.google_flights_browser.subprocess.Popen",
                return_value=FakeProcess(),
            ), patch(
                "travelbot.google_flights_browser._wait_for_devtools",
                return_value="ws://fake",
            ), patch(
                "travelbot.google_flights_browser._free_port",
                return_value=12345,
            ), patch.dict(sys.modules, {"playwright.sync_api": fake_module}), patch(
                "travelbot.google_flights_browser.os.killpg",
                side_effect=killpg,
            ):
                started = time.monotonic()
                with self.assertRaises(GoogleFlightsBrowserError) as raised:
                    with _raw_browser_session(
                        "/fake/chrome", deadline=time.monotonic() + 0.05
                    ) as browser:
                        self.assertIs(browser, fake_browser)
                        self.assertTrue(blocked.wait(2.0))
                        raise RuntimeError("Target page, context or browser has been closed")
                elapsed = time.monotonic() - started
            self.assertIn("timed out", str(raised.exception))
            self.assertLess(elapsed, 1.0)
            self.assertIn(signal.SIGKILL, signals)
            self.assertFalse(profile.exists())

    def test_raw_browser_session_watchdog_normal_return_after_deadline_is_timeout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "profile"
            profile.mkdir()
            unblocked = threading.Event()
            signals: list[int] = []

            class FakeProcess:
                pid = 999998

                def poll(self):
                    return None

                def wait(self, timeout=None):
                    return 0

                def kill(self):
                    unblocked.set()

            class FakeBrowser:
                def close(self) -> None:
                    pass

            fake_browser = FakeBrowser()

            class FakePlaywright:
                chromium = types.SimpleNamespace(
                    connect_over_cdp=lambda ws_url, timeout: fake_browser
                )

            class FakeContextManager:
                def __enter__(self):
                    return FakePlaywright()

                def __exit__(self, *args):
                    return False

            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = lambda: FakeContextManager()

            def killpg(pid: int, sig: int) -> None:
                signals.append(sig)
                if sig == signal.SIGKILL:
                    unblocked.set()

            with patch(
                "travelbot.google_flights_browser.tempfile.mkdtemp",
                return_value=str(profile),
            ), patch(
                "travelbot.google_flights_browser.subprocess.Popen",
                return_value=FakeProcess(),
            ), patch(
                "travelbot.google_flights_browser._wait_for_devtools",
                return_value="ws://fake",
            ), patch(
                "travelbot.google_flights_browser._free_port",
                return_value=12346,
            ), patch.dict(sys.modules, {"playwright.sync_api": fake_module}), patch(
                "travelbot.google_flights_browser.os.killpg",
                side_effect=killpg,
            ):
                with self.assertRaises(GoogleFlightsBrowserError) as raised:
                    with _raw_browser_session(
                        "/fake/chrome", deadline=time.monotonic() + 0.05
                    ) as browser:
                        self.assertIs(browser, fake_browser)
                        self.assertTrue(unblocked.wait(2.0))
                # Body returned normally after watchdog fired; session must
                # still surface a readable timeout error and clean up.
            self.assertIn("timed out", str(raised.exception))
            self.assertIn(signal.SIGKILL, signals)
            self.assertFalse(profile.exists())


class FakeCdpSession:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict | None]] = []

    def send(self, method: str, params: dict | None = None) -> None:
        self.sent.append((method, params))


class FakeContext:
    def __init__(self, page: FakePlaywrightPage) -> None:
        self.page = page
        self.cdp = FakeCdpSession()
        self.closed = False
        self.new_context_kwargs = None

    def new_page(self) -> FakePlaywrightPage:
        return self.page

    def new_cdp_session(self, page):
        return self.cdp

    def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self, page: FakePlaywrightPage) -> None:
        self.version = "161.0.8219.4"
        self.page = page
        self.context = FakeContext(page)
        self.context_kwargs: dict | None = None
        self.closed = False

    def new_context(self, **kwargs) -> FakeContext:
        self.context_kwargs = kwargs
        return self.context

    def close(self) -> None:
        self.closed = True


class BrowserFetchFunctionTests(unittest.TestCase):
    def _fake_session(self, browser: FakeBrowser):
        @contextmanager
        def session(executable: str, *, deadline: float):
            self.assertEqual(executable, "/fake/chrome")
            yield browser

        return session

    def test_AC5_fetch_uses_playwright_raw_browser_and_desktop_ua(self) -> None:
        page = FakePlaywrightPage()
        browser = FakeBrowser(page)
        query = query_for_test()
        page.state = make_state(found=10, has_button=False, text_head="done")
        adapter = FakePageAdapter(
            state_fn=lambda _: page.state,
            events=[("body", "rpc-body")],
        )
        with patch(
            "travelbot.google_flights_browser.find_chrome_executable",
            return_value="/fake/chrome",
        ), patch(
            "travelbot.google_flights_browser._raw_browser_session",
            self._fake_session(browser),
        ), patch(
            "travelbot.google_flights_browser._PlaywrightPageAdapter",
            return_value=adapter,
        ):
            result = fetch_page_with_browser(query, timeout_seconds=5.0)
        self.assertEqual(result.rpc_responses, ("rpc-body",))
        self.assertTrue(browser.context.closed)
        self.assertEqual(
            browser.context_kwargs,
            {
                "locale": "zh-TW",
                "timezone_id": "Asia/Taipei",
                "viewport": {"width": 1280, "height": 2400},
            },
        )
        methods = [method for method, _ in browser.context.cdp.sent]
        self.assertIn("Network.setUserAgentOverride", methods)
        ua = next(
            params
            for method, params in browser.context.cdp.sent
            if method == "Network.setUserAgentOverride"
        )
        self.assertIn("Chrome/161.0.0.0", ua["userAgent"])
        self.assertNotIn("HeadlessChrome", ua["userAgent"])
        self.assertEqual(adapter.navigated, [query.url()])

    def test_AC6_fetch_wraps_browser_errors_and_closes_context(self) -> None:
        page = FakePlaywrightPage()
        browser = FakeBrowser(page)
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(found=5, has_button=False)
        )
        # No RPC bodies -> PageRunner raises, and fetch wraps/closes cleanly.
        with patch(
            "travelbot.google_flights_browser.find_chrome_executable",
            return_value="/fake/chrome",
        ), patch(
            "travelbot.google_flights_browser._raw_browser_session",
            self._fake_session(browser),
        ), patch(
            "travelbot.google_flights_browser._PlaywrightPageAdapter",
            return_value=adapter,
        ):
            with self.assertRaises(GoogleFlightsBrowserError):
                fetch_page_with_browser(query_for_test(), timeout_seconds=5.0)
        self.assertTrue(browser.context.closed)

    def test_fetch_page_with_chrome_alias_uses_browser(self) -> None:
        page = FakePlaywrightPage()
        browser = FakeBrowser(page)
        adapter = FakePageAdapter(
            state_fn=lambda _: make_state(found=1, has_button=False),
            events=[("body", "body")],
        )
        with patch(
            "travelbot.google_flights_browser.find_chrome_executable",
            return_value="/fake/chrome",
        ), patch(
            "travelbot.google_flights_browser._raw_browser_session",
            self._fake_session(browser),
        ), patch(
            "travelbot.google_flights_browser._PlaywrightPageAdapter",
            return_value=adapter,
        ):
            result = fetch_page_with_chrome(query_for_test(), timeout_seconds=5.0)
        self.assertEqual(result.rpc_responses, ("body",))

    def test_raw_browser_session_cleans_process_and_profile_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "profile"
            profile.mkdir()

            class FakeProcess:
                pid = 999999

                def poll(self):
                    return None

                def wait(self, timeout=None):
                    return 0

            with patch(
                "travelbot.google_flights_browser.tempfile.mkdtemp",
                return_value=str(profile),
            ), patch(
                "travelbot.google_flights_browser.subprocess.Popen",
                return_value=FakeProcess(),
            ) as popen_mock, patch(
                "travelbot.google_flights_browser._wait_for_devtools",
                side_effect=TimeoutError("not ready"),
            ), patch(
                "travelbot.google_flights_browser.os.killpg"
            ) as killpg:
                with self.assertRaises(GoogleFlightsBrowserError) as raised:
                    from travelbot.google_flights_browser import _raw_browser_session

                    with _raw_browser_session("/fake/chrome", deadline=time.monotonic() + 1.0):
                        pass
            self.assertIn("timed out", str(raised.exception))
            self.assertFalse(profile.exists())
            killpg.assert_called()
            launch_args = popen_mock.call_args.args[0]
            self.assertIn("--use-mock-keychain", launch_args)
            self.assertIn("--headless=new", launch_args)


class OfflineSigningTests(unittest.TestCase):
    def _run_signing(
        self,
        *,
        results: list[dict],
        route_requests: list[object] | None = None,
    ):
        page = FakePlaywrightPage()
        browser = FakeBrowser(page)
        context = browser.context

        @contextmanager
        def session(executable: str, *, deadline: float):
            self.assertEqual(executable, "/fake/chrome")
            yield browser

        def evaluate(expression: str, arg=None):
            page.evaluated.append((expression, arg))
            if expression == _OFFLINE_SIGN_JS:
                return results
            return None

        page.evaluate = evaluate  # type: ignore[method-assign]
        with patch(
            "travelbot.google_flights_browser.find_chrome_executable",
            return_value="/fake/chrome",
        ), patch(
            "travelbot.google_flights_browser._raw_browser_session",
            session,
        ):
            signatures = sign_freqs_with_browser(
                "<html>page</html>",
                "https://www.google.com/travel/flights/search?tfs=x",
                "%.@.program",
                [("initial", "freq-initial"), ("loadmore", "freq-loadmore")],
                timeout_seconds=5.0,
            )
        return browser, context, page, signatures

    def test_AC1_AC4_signs_requests_with_expected_header_shape(self) -> None:
        results = [
            {
                "name": "initial",
                "ok": True,
                "sig": ";initial-signature",
                "gcMs": 1.6,
                "plyMs": 57.4,
            },
            {
                "name": "loadmore",
                "ok": True,
                "sig": ";loadmore-signature",
                "gcMs": 10.2,
                "plyMs": 49.0,
            },
        ]
        browser, context, page, signatures = self._run_signing(results=results)
        self.assertEqual([signature.name for signature in signatures], ["initial", "loadmore"])
        self.assertTrue(context.closed)
        self.assertEqual(context.closed, True)
        self.assertEqual(
            browser.context_kwargs["locale"],
            "zh-TW",
        )
        initial_header = json.loads(signatures[0].header)
        self.assertEqual(initial_header[0], ";initial-signature")
        self.assertIsNone(initial_header[1])
        self.assertEqual(initial_header[3], 57)
        self.assertEqual(initial_header[4], 2)
        self.assertEqual(initial_header[7], 0)
        self.assertEqual(initial_header[8], "5")
        self.assertNotIn("signature", repr(signatures[0]))
        evaluated_arg = page.evaluated[0][1]
        self.assertEqual(evaluated_arg["mnsUbf"], "%.@.program")
        self.assertEqual(
            evaluated_arg["cases"],
            [["initial", "freq-initial"], ["loadmore", "freq-loadmore"]],
        )
        self.assertEqual(page.goto_calls[0][0], "https://www.google.com/travel/flights/search?tfs=x")

    def test_AC4_offline_route_fulfills_page_bscframe_and_blocks_external_requests(self) -> None:
        page = FakePlaywrightPage()
        browser = FakeBrowser(page)
        captured: list[dict] = []

        class Route:
            def __init__(self, url: str, resource_type: str) -> None:
                self.request = type(
                    "Req", (), {"url": url, "resource_type": resource_type}
                )()

            def fulfill(self, **kwargs) -> None:
                captured.append(kwargs)

        @contextmanager
        def session(executable: str, *, deadline: float):
            yield browser

        def evaluate(expression: str, arg=None):
            if expression == _OFFLINE_SIGN_JS:
                return [
                    {"name": "initial", "ok": True, "sig": ";sig", "gcMs": 1, "plyMs": 2}
                ]
            return None

        page.evaluate = evaluate  # type: ignore[method-assign]
        with patch(
            "travelbot.google_flights_browser.find_chrome_executable",
            return_value="/fake/chrome",
        ), patch(
            "travelbot.google_flights_browser._raw_browser_session",
            session,
        ):
            sign_freqs_with_browser(
                "<html>page</html>",
                "https://www.google.com/travel/flights/search?tfs=x",
                "%.@.program",
                [("initial", "freq")],
                timeout_seconds=5.0,
            )
        handler = getattr(page, "route_handler")
        handler(Route("https://www.google.com/travel/flights/search?tfs=x", "document"))
        handler(Route("https://www.google.com/_/FlightsFrontendUi/bscframe", "document"))
        handler(Route("https://www.google.com/other.js", "script"))
        self.assertEqual(captured[0]["body"], "<html>page</html>")
        self.assertEqual(captured[1]["body"], "<!DOCTYPE html>")
        self.assertEqual(captured[2]["body"], "")

    def test_AC6_signing_errors_and_missing_results_raise(self) -> None:
        for results, message in (
            (
                [{"name": "initial", "ok": False, "error": "VM failed"}],
                "VM failed",
            ),
            (
                [{"name": "initial", "ok": True, "sig": ""}],
                "empty signature",
            ),
            ([], "omitted a signature"),
        ):
            with self.subTest(message=message):
                page = FakePlaywrightPage()
                browser = FakeBrowser(page)

                @contextmanager
                def session(executable: str, *, deadline: float):
                    yield browser

                def evaluate(expression: str, arg=None):
                    if expression == _OFFLINE_SIGN_JS:
                        return results
                    return None

                page.evaluate = evaluate  # type: ignore[method-assign]
                with patch(
                    "travelbot.google_flights_browser.find_chrome_executable",
                    return_value="/fake/chrome",
                ), patch(
                    "travelbot.google_flights_browser._raw_browser_session",
                    session,
                ):
                    with self.assertRaises(GoogleFlightsBrowserError) as raised:
                        sign_freqs_with_browser(
                            "<html>page</html>",
                            "https://www.google.com/travel/flights/search?tfs=x",
                            "%.@.program",
                            [("initial", "freq")],
                            timeout_seconds=5.0,
                        )
                self.assertIn(message, str(raised.exception))

    def test_empty_cases_skips_browser_launch(self) -> None:
        with patch(
            "travelbot.google_flights_browser.find_chrome_executable",
            side_effect=AssertionError("must not resolve browser"),
        ):
            self.assertEqual(
                sign_freqs_with_browser(
                    "<html>",
                    "https://www.google.com/travel/flights/search",
                    "%.@.x",
                    [],
                ),
                [],
            )


if __name__ == "__main__":
    unittest.main()
