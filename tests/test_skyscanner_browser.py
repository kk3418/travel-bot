from __future__ import annotations

import json
import time
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

from travelbot import skyscanner_browser
from travelbot.google_flights_browser import GoogleFlightsBrowserError
from travelbot.skyscanner_browser import (
    SkyscannerBrowserError,
    _ResponseCollector,
    _translate_browser_error,
    fetch_page_with_browser,
)
from travelbot.skyscanner_provider import SkyscannerQuery

FIXTURE = json.loads(
    (
        __import__("pathlib").Path(__file__).resolve().parent
        / "fixtures"
        / "skyscanner_search.json"
    ).read_text(encoding="utf-8")
)
QUERY = SkyscannerQuery("TPE", "FUK", date(2026, 12, 30), date(2027, 1, 6))


class FakeBrowserResponse:
    def __init__(self, url, status=200, body=None, *, text=None):
        self.url = url
        self.status = status
        self._text = text if text is not None else json.dumps(body)
        self.request = object()

    def text(self):
        return self._text


class FakeCDP:
    def __init__(self):
        self.sent = []

    def send(self, method, params=None):
        self.sent.append((method, params))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakePage:
    def __init__(self, responses=None, evaluate_result=None, goto_error=None):
        self.handlers = {}
        self.responses = list(responses or [])
        self.evaluate_result = evaluate_result or {
            "url": QUERY.url(),
            "title": "Skyscanner",
            "text": "搜尋結果",
        }
        self.goto_error = goto_error
        self.goto_calls = []
        self.default_timeout = None
        self.wait_calls = 0
        self._evaluate_results = None

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def set_default_timeout(self, timeout):
        self.default_timeout = timeout

    def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        if self.goto_error is not None:
            raise self.goto_error
        for response in self.responses:
            for handler in self.handlers.get("response", []):
                handler(response)

    def evaluate(self, script):
        return self.evaluate_result

    def wait_for_timeout(self, ms):
        self.wait_calls += 1
        time.sleep(max(0.0, ms) / 1000.0)


class FakeContext:
    def __init__(self, page):
        self.page = page
        self.cdp = FakeCDP()
        self.closed = False
        self.context_kwargs = None

    def new_page(self):
        return self.page

    def new_cdp_session(self, page):
        return self.cdp

    def close(self):
        self.closed = True


class FakeBrowser:
    version = "161.0.0.0"

    def __init__(self, page):
        self.page = page
        self.context = None

    def new_context(self, **kwargs):
        self.context = FakeContext(self.page)
        self.context.context_kwargs = kwargs
        return self.context


class FakeRuntime:
    def __init__(self, browser, *, find_error=None, session_error=None, executable="/fake/chrome"):
        self.browser = browser
        self.find_error = find_error
        self.session_error = session_error
        self.executable = executable
        self.session_calls = []

    def find_chrome_executable(self, override=None):
        if self.find_error is not None:
            raise self.find_error
        return self.executable

    @contextmanager
    def _raw_browser_session(self, executable, *, deadline):
        self.session_calls.append((executable, deadline))
        if self.session_error is not None:
            raise self.session_error
        yield self.browser

    @staticmethod
    def _desktop_user_agent(version):
        return f"Mozilla/5.0 Chrome/{version} Safari/537.36"


class ResponseCollectorTests(unittest.TestCase):
    def test_AC4_collects_complete_payload_and_ignores_other_radar(self) -> None:
        collector = _ResponseCollector()
        collector.on_response(
            FakeBrowserResponse("https://example.test/other", body={"x": 1})
        )
        collector.on_response(
            FakeBrowserResponse(
                "https://www.skyscanner.com.tw/g/radar/api/v2/web-unified-search/",
                body={"context": {"status": "incomplete"}},
            )
        )
        self.assertIsNone(collector.complete_payload)
        self.assertIsNone(collector.failure)
        collector.on_response(
            FakeBrowserResponse(
                "https://www.skyscanner.com.tw/g/radar/api/v2/web-unified-search/S1",
                body=FIXTURE,
            )
        )
        self.assertEqual(collector.complete_payload, FIXTURE)
        self.assertFalse(collector.blocked)

    def test_AC4_detects_blocked_http_403_and_failures(self) -> None:
        collector = _ResponseCollector()
        collector.on_response(
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/",
                status=403,
                text='{"reason":"blocked","redirect_to":"/sttc/px/captcha-v2/x"}',
            )
        )
        self.assertTrue(collector.blocked)

        collector = _ResponseCollector()
        collector.on_response(
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/",
                status=403,
                text="not json",
            )
        )
        self.assertEqual(collector.failure, "Skyscanner fallback API returned HTTP 403.")

        collector = _ResponseCollector()
        collector.on_response(
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/",
                status=503,
                text="unavailable",
            )
        )
        self.assertEqual(collector.failure, "Skyscanner fallback API returned HTTP 503.")

        collector = _ResponseCollector()
        collector.on_response(
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/",
                status=200,
                text="not-json",
            )
        )
        self.assertEqual(collector.failure, "Skyscanner fallback API returned malformed JSON.")

    def test_AC4_rejects_complete_without_results_key(self) -> None:
        collector = _ResponseCollector()
        collector.on_response(
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/",
                body={"context": {"status": "complete"}, "itineraries": {}},
            )
        )
        self.assertIsNone(collector.complete_payload)


class SkyscannerBrowserTests(unittest.TestCase):
    def test_AC4_fetch_uses_raw_runtime_cdp_ua_and_returns_complete_payload(self) -> None:
        responses = [
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/",
                body={"context": {"status": "incomplete"}},
            ),
            FakeBrowserResponse(
                "/g/radar/api/v2/web-unified-search/SECRET-SESSION",
                body=FIXTURE,
            ),
        ]
        page = FakePage(responses=responses)
        browser = FakeBrowser(page)
        runtime = FakeRuntime(browser)
        with patch.object(skyscanner_browser, "_browser_runtime", runtime):
            page_result = fetch_page_with_browser(QUERY, timeout_seconds=5.0)
        self.assertEqual(page_result.payload, FIXTURE)
        self.assertEqual(page.goto_calls[0][0], QUERY.url())
        self.assertGreater(page.default_timeout, 0)
        self.assertIsNotNone(browser.context)
        self.assertTrue(browser.context.closed)
        self.assertEqual(browser.context.context_kwargs["locale"], "zh-TW")
        self.assertEqual(browser.context.context_kwargs["timezone_id"], "Asia/Taipei")
        methods = [name for name, _ in browser.context.cdp.sent]
        self.assertIn("Network.enable", methods)
        self.assertIn("Network.setUserAgentOverride", methods)
        ua_call = next(
            params
            for name, params in browser.context.cdp.sent
            if name == "Network.setUserAgentOverride"
        )
        self.assertEqual(
            ua_call["userAgent"],
            "Mozilla/5.0 Chrome/161.0.0.0 Safari/537.36",
        )
        self.assertEqual(ua_call["acceptLanguage"], "zh-TW,zh;q=0.9,en;q=0.8")
        self.assertEqual(runtime.session_calls[0][0], "/fake/chrome")
        self.assertGreater(runtime.session_calls[0][1], time.monotonic() - 0.1)
        self.assertLessEqual(runtime.session_calls[0][1], time.monotonic() + 5.0)

    def test_AC4_fetch_detects_captcha_page_and_closes_context(self) -> None:
        page = FakePage(
            evaluate_result={
                "url": "https://www.skyscanner.com.tw/sttc/px/captcha-v2/index.html",
                "title": "Skyscanner",
                "text": "Are you a person or a robot?",
            }
        )
        browser = FakeBrowser(page)
        runtime = FakeRuntime(browser)
        with patch.object(skyscanner_browser, "_browser_runtime", runtime):
            with self.assertRaises(SkyscannerBrowserError) as raised:
                fetch_page_with_browser(QUERY, timeout_seconds=2.0)
        self.assertIn("captcha", str(raised.exception))
        self.assertNotIn("Google Flights", str(raised.exception))
        self.assertTrue(browser.context.closed)

    def test_AC4_fetch_times_out_when_no_complete_response(self) -> None:
        page = FakePage()
        browser = FakeBrowser(page)
        runtime = FakeRuntime(browser)
        with patch.object(skyscanner_browser, "_browser_runtime", runtime):
            with self.assertRaises(SkyscannerBrowserError) as raised:
                fetch_page_with_browser(QUERY, timeout_seconds=0.05)
        self.assertIn("逾時", str(raised.exception))
        self.assertTrue(browser.context.closed)

    def test_AC4_runtime_errors_are_translated_without_google_branding(self) -> None:
        runtime = FakeRuntime(
            FakeBrowser(FakePage()),
            session_error=GoogleFlightsBrowserError(
                "Google Flights browser request timed out."
            ),
        )
        with patch.object(skyscanner_browser, "_browser_runtime", runtime):
            with self.assertRaises(SkyscannerBrowserError) as raised:
                fetch_page_with_browser(QUERY, timeout_seconds=2.0)
        self.assertIn("Skyscanner", str(raised.exception))
        self.assertIn("逾時", str(raised.exception))
        self.assertNotIn("Google Flights", str(raised.exception))

        translated = _translate_browser_error(
            GoogleFlightsBrowserError(
                "找不到可用的 Chromium 執行檔；請執行 `python -m playwright install chromium` 或設定 TRAVEL_BOT_CHROME_PATH。"
            )
        )
        self.assertEqual(
            str(translated),
            "找不到可用的 Chromium 執行檔；請執行 `python -m playwright install chromium` 或設定 TRAVEL_BOT_CHROME_PATH。",
        )
        translated = _translate_browser_error(
            GoogleFlightsBrowserError(
                "找不到 Playwright 套件；請執行 `pip install -e .` 後再執行 `python -m playwright install chromium`。"
            )
        )
        self.assertEqual(
            str(translated),
            "找不到 Playwright 套件；請執行 `pip install -e .` 後再執行 `python -m playwright install chromium`。",
        )
        translated = _translate_browser_error(
            GoogleFlightsBrowserError("找不到可用的瀏覽器執行檔；請安裝")
        )
        self.assertIn("找不到可用的 Chromium 執行檔", str(translated))
        self.assertNotIn("fallback 失敗", str(translated))

        translated = _translate_browser_error(
            GoogleFlightsBrowserError("Google Flights page navigation failed: boom")
        )
        self.assertNotIn("Google Flights", str(translated))
        self.assertIn("Skyscanner", str(translated))

    def test_AC4_goto_failure_is_translated_and_closes_context(self) -> None:
        page = FakePage(goto_error=RuntimeError("Google Flights page navigation failed"))
        browser = FakeBrowser(page)
        runtime = FakeRuntime(browser)
        with patch.object(skyscanner_browser, "_browser_runtime", runtime):
            with self.assertRaises(SkyscannerBrowserError) as raised:
                fetch_page_with_browser(QUERY, timeout_seconds=2.0)
        self.assertNotIn("Google Flights", str(raised.exception))
        self.assertTrue(browser.context.closed)

    def test_AC4_find_chrome_failure_is_translated(self) -> None:
        runtime = FakeRuntime(
            FakeBrowser(FakePage()),
            find_error=GoogleFlightsBrowserError("Google Flights browser unavailable"),
        )
        with patch.object(skyscanner_browser, "_browser_runtime", runtime):
            with self.assertRaises(SkyscannerBrowserError) as raised:
                fetch_page_with_browser(QUERY, timeout_seconds=2.0)
        self.assertNotIn("Google Flights", str(raised.exception))
        self.assertIn("Skyscanner", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
