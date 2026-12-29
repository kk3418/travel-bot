from __future__ import annotations

import json
import unittest
from datetime import date
from unittest.mock import patch

import httpx

from travelbot.skyscanner_provider import (
    SkyscannerBlocked,
    SkyscannerPage,
    SkyscannerQuery,
    SkyscannerSourceError,
    _SearchFetchState,
)
from travelbot.skyscanner_transport import (
    DEFAULT_SESSION_TTL_SECONDS,
    SkyscannerHttpTransport,
    extract_flight_search_config,
)

FIXTURE = json.loads(
    (
        __import__("pathlib").Path(__file__).resolve().parent
        / "fixtures"
        / "skyscanner_search.json"
    ).read_text(encoding="utf-8")
)
QUERY = SkyscannerQuery("TPE", "FUK", date(2026, 12, 30), date(2027, 1, 6))
QUERY_2 = SkyscannerQuery("TPE", "FUK", date(2027, 1, 10), date(2027, 1, 17))
QUERY_NRT = SkyscannerQuery("TPE", "NRT", date(2027, 1, 10), date(2027, 1, 17))


def make_search_html(
    origin: str = "TPE",
    destination: str = "FUK",
    origin_entity: str = "128667054",
    dest_entity: str = "128667957",
) -> str:
    config = {
        "cabinClass": "Economy",
        "adults": 1,
        "children": 0,
        "tripType": "return",
        "outboundDate": "2026-12-30",
        "inboundDate": "2027-01-06",
        "origin": {"entityId": origin_entity, "id": origin},
        "destination": {"entityId": dest_entity, "id": destination},
    }
    return (
        "<html><body><script>window.__internal = {\"flightSearch\": "
        + json.dumps(config)
        + ", \"viewId\": \"11111111-1111-4111-8111-111111111111\"};"
        + "</script></body></html>"
    )


def make_complete() -> dict:
    return json.loads(json.dumps(FIXTURE))


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: object = None,
        *,
        text: str | None = None,
        url: str = "",
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)
        self.url = url

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeCookies:
    def __init__(self) -> None:
        self.clear_calls = 0

    def clear(self) -> None:
        self.clear_calls += 1


class FakeClient:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.cookies = FakeCookies()
        self.calls: list[tuple[str, str, dict]] = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.handler("GET", url, kwargs)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.handler("POST", url, kwargs)

    def close(self) -> None:
        self.closed = True


class SkyscannerTransportTests(unittest.TestCase):
    def make_transport(self, client, *, fallback=None, clock=None):
        return SkyscannerHttpTransport(
            http_client=client,
            fallback_fetch=fallback,
            clock=clock or (lambda: 1000.0),
            poll_interval_seconds=0.0,
        )

    def test_AC2_http_create_poll_complete_and_headers(self) -> None:
        poll_responses = iter(
            [
                FakeResponse(
                    payload={
                        "context": {
                            "status": "incomplete",
                            "sessionId": "POLL-SECRET-123",
                        }
                    }
                ),
                FakeResponse(payload=make_complete()),
            ]
        )
        page_count = 0

        def handler(method, url, kwargs):
            nonlocal page_count
            if method == "GET" and "/transport/flights/" in url:
                page_count += 1
                return FakeResponse(text=make_search_html(), url=url)
            if method == "POST" and url.endswith("/web-unified-search/"):
                return FakeResponse(
                    payload={
                        "context": {
                            "status": "incomplete",
                            "sessionId": "POLL-SECRET-123",
                        },
                        "itineraries": {"results": []},
                    }
                )
            if method == "GET" and "/web-unified-search/POLL-SECRET-123" in url:
                return next(poll_responses)
            raise AssertionError((method, url))

        client = FakeClient(handler)
        fallback_calls = []
        transport = self.make_transport(
            client,
            fallback=lambda query, timeout: fallback_calls.append(query) or SkyscannerPage(payload=make_complete()),
        )
        with self.assertLogs("travelbot.skyscanner_transport", level="INFO") as logs:
            page = transport.fetch(QUERY, timeout_seconds=30.0)
        self.assertEqual(page.payload["context"]["status"], "complete")
        self.assertEqual(len(page.payload["itineraries"]["results"]), 6)
        self.assertEqual(page_count, 1)
        self.assertEqual(fallback_calls, [])
        post_call = next(call for call in client.calls if call[0] == "POST")
        headers = post_call[2]["headers"]
        self.assertEqual(headers["X-Skyscanner-ChannelId"], "website")
        self.assertEqual(headers["X-Skyscanner-Market"], "TW")
        self.assertEqual(headers["X-Skyscanner-Locale"], "zh-TW")
        self.assertEqual(headers["X-Skyscanner-Currency"], "TWD")
        self.assertEqual(
            headers["X-Skyscanner-ViewId"],
            "11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(
            post_call[2]["json"]["legs"][0]["legOrigin"]["entityId"],
            "128667054",
        )
        self.assertEqual(
            post_call[2]["json"]["legs"][0]["legDestination"]["entityId"],
            "128667957",
        )
        self.assertTrue(any("Skyscanner transport=http TPE->FUK" in line for line in logs.output))
        self.assertFalse(any("POLL-SECRET-123" in line for line in logs.output))

    def test_AC2_session_reused_within_ttl_and_refetched_at_boundary_for_new_route(self) -> None:
        now = [1000.0]
        scripts: dict[str, list[FakeResponse]] = {}
        page_calls: list[str] = []

        def handler(method, url, kwargs):
            if method == "GET" and "/transport/flights/" in url:
                page_calls.append(url)
                if "/tpe/nrt/" in url:
                    return FakeResponse(
                        text=make_search_html("TPE", "NRT", "1", "999"),
                        url=url,
                    )
                return FakeResponse(text=make_search_html(), url=url)
            if method == "POST":
                return FakeResponse(payload=make_complete())
            raise AssertionError((method, url))

        client = FakeClient(handler)
        transport = self.make_transport(client, clock=lambda: now[0])
        self.assertEqual(DEFAULT_SESSION_TTL_SECONDS, 600.0)
        transport.fetch(QUERY, timeout_seconds=30.0)
        self.assertEqual(len(page_calls), 1)

        now[0] += 599.0
        transport.fetch(QUERY_2, timeout_seconds=30.0)
        self.assertEqual(len(page_calls), 1, "session should be reused within 10 minutes")

        now[0] += 1.0  # reaches the 600s boundary
        transport.fetch(QUERY_2, timeout_seconds=30.0)
        self.assertEqual(len(page_calls), 2)

        # A new route without cached entityIds fetches that route's page and
        # merges the new entities without dropping earlier ones.
        transport.fetch(QUERY_NRT, timeout_seconds=30.0)
        self.assertEqual(len(page_calls), 3)
        self.assertIn("/tpe/nrt/", page_calls[-1])
        transport.fetch(QUERY, timeout_seconds=30.0)
        self.assertEqual(len(page_calls), 3)
        # The NRT query used its own entity ids.
        post_nrt = [c for c in client.calls if c[0] == "POST"][-2]
        self.assertEqual(
            post_nrt[2]["json"]["legs"][0]["legDestination"]["entityId"], "999"
        )

    def test_AC3_blocked_refreshes_once_then_uses_fallback_once_and_stops(self) -> None:
        page_count = 0
        post_count = 0

        def handler(method, url, kwargs):
            nonlocal page_count, post_count
            if method == "GET" and "/transport/flights/" in url:
                page_count += 1
                return FakeResponse(text=make_search_html(), url=url)
            if method == "POST":
                post_count += 1
                return FakeResponse(
                    status_code=403,
                    payload={
                        "reason": "blocked",
                        "redirect_to": "/sttc/px/captcha-v2/index.html?uuid=SECRET",
                    },
                )
            raise AssertionError((method, url))

        client = FakeClient(handler)
        fallback_calls = []
        state = _SearchFetchState()

        def fallback(query, timeout):
            fallback_calls.append(query)
            return SkyscannerPage(payload=make_complete())

        transport = self.make_transport(client, fallback=fallback)
        with self.assertLogs("travelbot.skyscanner_transport", level="INFO") as logs:
            page = transport.fetch(QUERY, timeout_seconds=30.0, state=state)
        self.assertEqual(page.payload["context"]["status"], "complete")
        self.assertEqual(page_count, 2)
        self.assertEqual(post_count, 2)
        self.assertEqual(len(fallback_calls), 1)
        self.assertTrue(state.fallback_attempted)
        self.assertGreaterEqual(client.cookies.clear_calls, 2)
        text = "\n".join(logs.output)
        self.assertIn("refreshing session after blocked response", text)
        self.assertIn("Skyscanner transport=playwright_fallback reason=blocked", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("captcha-v2/index", text)

        # A second fetch in the same provider search must not use fallback again.
        with self.assertRaises(SkyscannerSourceError):
            transport.fetch(QUERY, timeout_seconds=30.0, state=state)
        self.assertEqual(len(fallback_calls), 1)

    def test_AC3_blocked_refreshes_once_then_succeeds_over_http_without_fallback(self) -> None:
        page_count = 0
        post_count = 0

        def handler(method, url, kwargs):
            nonlocal page_count, post_count
            if method == "GET" and "/transport/flights/" in url:
                page_count += 1
                return FakeResponse(text=make_search_html(), url=url)
            if method == "POST":
                post_count += 1
                if post_count == 1:
                    return FakeResponse(
                        status_code=403,
                        payload={
                            "reason": "blocked",
                            "redirect_to": "/sttc/px/captcha-v2/index.html",
                        },
                    )
                return FakeResponse(payload=make_complete())
            raise AssertionError((method, url))

        client = FakeClient(handler)
        fallback_calls = []
        state = _SearchFetchState()
        transport = self.make_transport(
            client,
            fallback=lambda q, t: fallback_calls.append(q)
            or SkyscannerPage(payload=make_complete()),
        )
        page = transport.fetch(QUERY, timeout_seconds=30.0, state=state)
        self.assertEqual(page.payload["context"]["status"], "complete")
        self.assertEqual(page_count, 2)
        self.assertEqual(post_count, 2)
        self.assertEqual(fallback_calls, [])
        self.assertFalse(state.fallback_attempted)
        self.assertEqual(client.cookies.clear_calls, 1)

    def test_AC3_non_200_challenge_page_is_treated_as_blocked(self) -> None:
        challenge_html = (
            "<html><body>Are you a person or a robot? "
            "/sttc/px/captcha-v2/index.html?uuid=SECRET-UUID</body></html>"
        )
        client = FakeClient(
            lambda method, url, kwargs: FakeResponse(
                status_code=503, text=challenge_html, url=url
            )
        )
        fallback_calls = []

        def fallback(query, timeout):
            fallback_calls.append(query)
            return SkyscannerPage(payload=make_complete())

        transport = self.make_transport(client, fallback=fallback)
        page = transport.fetch(QUERY, timeout_seconds=30.0)
        self.assertEqual(page.payload["context"]["status"], "complete")
        self.assertEqual(len(fallback_calls), 1)
        self.assertEqual(len([c for c in client.calls if c[0] == "GET"]), 2)

    def test_AC3_blocked_search_page_and_fallback_failure_is_readable_without_secrets(self) -> None:
        challenge_html = (
            "<html><body>Are you a person or a robot? "
            "/sttc/px/captcha-v2/index.html?uuid=SECRET-UUID</body></html>"
        )
        client = FakeClient(
            lambda method, url, kwargs: FakeResponse(text=challenge_html, url=url)
        )

        def failing_fallback(query, timeout):
            raise SkyscannerSourceError("Skyscanner 被反爬驗證擋下（captcha）。")

        transport = self.make_transport(client, fallback=failing_fallback)
        with self.assertLogs("travelbot.skyscanner_transport", level="INFO") as logs:
            with self.assertRaises(SkyscannerSourceError) as raised:
                transport.fetch(QUERY, timeout_seconds=30.0)
        message = str(raised.exception)
        self.assertIn("captcha", message)
        self.assertIn("Skyscanner", message)
        self.assertNotIn("Google Flights", message)
        self.assertNotIn("SECRET-UUID", message)
        log_text = "\n".join(logs.output)
        self.assertNotIn("SECRET-UUID", log_text)
        self.assertIn(
            "Skyscanner transport=playwright_fallback status=error reason=captcha",
            log_text,
        )
        self.assertEqual(len([c for c in client.calls if c[0] == "GET"]), 2)

    def test_AC8_non_blocked_errors_retryable_no_fallback_no_invalidation(self) -> None:
        state = _SearchFetchState()
        fallback_calls = []
        for response in (
            FakeResponse(status_code=500, payload={"error": "boom"}),
            FakeResponse(status_code=200, payload=None, text="not json"),
            FakeResponse(payload={"context": {"status": "unknown"}}),
            FakeResponse(payload={"context": {"status": "complete"}}),
        ):
            client = FakeClient(
                lambda method, url, kwargs, response=response: (
                    FakeResponse(text=make_search_html(), url=url)
                    if method == "GET" and "/transport/flights/" in url
                    else response
                )
            )
            transport = self.make_transport(
                client,
                fallback=lambda q, t: fallback_calls.append(q) or SkyscannerPage(payload=make_complete()),
            )
            with self.subTest(response=response.status_code):
                with self.assertRaises(SkyscannerSourceError):
                    transport.fetch(QUERY, timeout_seconds=30.0, state=state)
            self.assertEqual(fallback_calls, [])
            self.assertFalse(state.fallback_attempted)
            self.assertEqual(client.cookies.clear_calls, 0)

    def test_AC8_http_exception_is_sanitized(self) -> None:
        def handler(method, url, kwargs):
            if method == "GET" and "/transport/flights/" in url:
                return FakeResponse(text=make_search_html(), url=url)
            raise httpx.ConnectError(
                "failed https://www.skyscanner.com.tw/g/radar/api/v2/"
                "web-unified-search/SECRET-SESSION?cookie=SECRET-COOKIE"
            )

        client = FakeClient(handler)
        transport = self.make_transport(client)
        with self.assertRaises(SkyscannerSourceError) as raised:
            transport.fetch(QUERY, timeout_seconds=30.0)
        message = str(raised.exception)
        self.assertEqual(message, "Skyscanner request failed.")
        self.assertNotIn("SECRET", message)

    def test_AC8_poll_timeout_is_retryable_and_never_returns_partial(self) -> None:
        now = [1000.0]

        def fake_sleep(seconds):
            now[0] += seconds

        def handler(method, url, kwargs):
            if method == "GET" and "/transport/flights/" in url:
                return FakeResponse(text=make_search_html(), url=url)
            if method == "POST":
                return FakeResponse(
                    payload={
                        "context": {
                            "status": "incomplete",
                            "sessionId": "SECRET-SID",
                        },
                        "itineraries": {"results": FIXTURE["itineraries"]["results"][:1]},
                    }
                )
            if method == "GET":
                return FakeResponse(
                    payload={
                        "context": {
                            "status": "incomplete",
                            "sessionId": "SECRET-SID",
                        }
                    }
                )
            raise AssertionError

        client = FakeClient(handler)
        transport = SkyscannerHttpTransport(
            http_client=client,
            clock=lambda: now[0],
            poll_interval_seconds=1.0,
        )
        with patch("travelbot.skyscanner_transport.time.sleep", side_effect=fake_sleep):
            with self.assertRaises(TimeoutError) as raised:
                transport.fetch(QUERY, timeout_seconds=3.0)
        self.assertIn("Skyscanner 查詢逾時", str(raised.exception))
        self.assertNotIn("SECRET-SID", str(raised.exception))

    def test_AC8_complete_empty_results_returned_but_missing_results_is_error(self) -> None:
        empty = {"context": {"status": "complete"}, "itineraries": {"results": []}}
        client = FakeClient(
            lambda method, url, kwargs: (
                FakeResponse(text=make_search_html(), url=url)
                if method == "GET"
                else FakeResponse(payload=empty)
            )
        )
        transport = self.make_transport(client)
        page = transport.fetch(QUERY, timeout_seconds=30.0)
        self.assertEqual(page.payload, empty)

        missing = {"context": {"status": "complete"}, "itineraries": {}}
        client2 = FakeClient(
            lambda method, url, kwargs: (
                FakeResponse(text=make_search_html(), url=url)
                if method == "GET"
                else FakeResponse(payload=missing)
            )
        )
        with self.assertRaises(SkyscannerSourceError):
            self.make_transport(client2).fetch(QUERY, timeout_seconds=30.0)

    def test_AC1_close_and_invalidate_session_clear_cookies(self) -> None:
        client = FakeClient(
            lambda method, url, kwargs: (
                FakeResponse(text=make_search_html(), url=url)
                if method == "GET"
                else FakeResponse(payload=make_complete())
            )
        )
        transport = self.make_transport(client)
        transport.fetch(QUERY, timeout_seconds=30.0)
        self.assertIsNotNone(transport._session)
        transport.invalidate_session()
        self.assertIsNone(transport._session)
        self.assertEqual(client.cookies.clear_calls, 1)
        transport.close()
        self.assertTrue(client.closed)

    def test_AC1_extract_config_rejects_malformed_page(self) -> None:
        with self.assertRaises(SkyscannerSourceError):
            extract_flight_search_config("<html>no config</html>")
        config = extract_flight_search_config(make_search_html())
        self.assertEqual(config["origin"]["id"], "TPE")


if __name__ == "__main__":
    unittest.main()
