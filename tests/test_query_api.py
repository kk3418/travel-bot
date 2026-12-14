from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    make_date_result,
    make_offer,
    make_settings,
)
from travelbot.api import (
    QUERY_NO_RESULTS_MESSAGE,
    QUERY_TOKEN_UNCONFIGURED_MESSAGE,
    _authorized,
    _serialize_outcome,
    create_app,
)
from travelbot.models import SearchOutcome
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
TOKEN = "test-query-token-0123456789abcdef"
DEPARTURE_DATES = tuple(date(2027, 2, 8) + timedelta(days=i) for i in range(15))


def provider_results() -> tuple:
    return tuple(
        make_date_result(
            departure_date,
            offers=(make_offer(departure_date=departure_date),),
        )
        for departure_date in DEPARTURE_DATES
    )


class QueryApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name), query_token=TOKEN, daily_search_limit=1
        )
        self.store = NotificationStore(Path(self.temp_dir.name) / "state.sqlite3")
        self.provider = FakeFlightProvider(results=provider_results())
        self.line = FakeLineClient()
        self.app = create_app(
            self.settings,
            provider=self.provider,
            line_client=self.line,
            store=self.store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.store.close()
        self.temp_dir.cleanup()

    def _auth_headers(self, token: str = TOKEN) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def test_ac1_returns_full_json_search_result(self) -> None:
        response = await self.client.get("/query", headers=self._auth_headers())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(len(payload["offers"]), 15)
        first = payload["offers"][0]
        self.assertEqual(first["origin"], "TPE")
        self.assertEqual(first["destination"], "FUK")
        self.assertEqual(first["departure_date"], "2027-02-08")
        self.assertEqual(first["return_date"], "2027-02-13")
        self.assertEqual(first["airline_code"], "IT")
        self.assertEqual(first["total_price_twd"], 16780)
        self.assertIn("booking_url", first)
        self.assertIn("queried_at", first)
        searched_dates = {offer["departure_date"] for offer in payload["offers"]}
        self.assertEqual(len(searched_dates), 15)

    async def test_ac1_results_status_has_no_message_field(self) -> None:
        response = await self.client.get("/query", headers=self._auth_headers())
        self.assertNotIn("message", response.json())

    async def test_ac2_second_query_reuses_cache_and_quota(self) -> None:
        first = await self.client.get("/query", headers=self._auth_headers())
        second = await self.client.get("/query", headers=self._auth_headers())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.content, second.content)
        self.assertEqual(len(self.provider.plans), 1)

    async def test_ac3_quota_exhausted_returns_status_without_search(self) -> None:
        # A LINE query earlier in the day already spent the single search.
        claimed = self.store.claim_search(NOW.date(), NOW, daily_limit=1)
        self.assertTrue(claimed)
        response = await self.client.get("/query", headers=self._auth_headers())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "quota_exhausted")
        self.assertEqual(payload["message"], QUOTA_EXHAUSTED_MESSAGE)
        self.assertEqual(payload["offers"], [])
        self.assertEqual(len(self.provider.plans), 0)

    async def test_ac4_missing_or_wrong_token_is_unauthorized(self) -> None:
        for headers in (
            {},
            {"Authorization": f"Bearer wrong-token"},
            {"Authorization": TOKEN},
            {"Authorization": f"Basic {TOKEN}"},
            {"Authorization": "Bearer "},
        ):
            with self.subTest(headers=headers):
                response = await self.client.get("/query", headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})
        self.assertEqual(len(self.provider.plans), 0)

    async def test_ac5_unconfigured_token_fails_closed(self) -> None:
        settings = make_settings(Path(self.temp_dir.name), query_token="")
        app = create_app(
            settings,
            provider=self.provider,
            line_client=self.line,
            store=self.store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get(
                "/query", headers={"Authorization": f"Bearer {TOKEN}"}
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(), {"error": QUERY_TOKEN_UNCONFIGURED_MESSAGE}
        )
        self.assertEqual(len(self.provider.plans), 0)

    async def test_ac6_unconfigured_provider_returns_status_json(self) -> None:
        provider = FakeFlightProvider(configured=False)
        settings = make_settings(Path(self.temp_dir.name), query_token=TOKEN)
        store = NotificationStore(Path(self.temp_dir.name) / "s2.sqlite3")
        app = create_app(
            settings,
            provider=provider,
            line_client=self.line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                response = await client.get(
                    "/query", headers=self._auth_headers()
                )
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["status"], "unconfigured")
            self.assertEqual(payload["message"], SOURCE_UNCONFIGURED_MESSAGE)
            self.assertEqual(payload["offers"], [])
        finally:
            store.close()

    async def test_ac6_provider_error_returns_error_status_json(self) -> None:
        provider = FakeFlightProvider(error=RuntimeError("upstream exploded"))
        settings = make_settings(Path(self.temp_dir.name), query_token=TOKEN)
        store = NotificationStore(Path(self.temp_dir.name) / "s3.sqlite3")
        app = create_app(
            settings,
            provider=provider,
            line_client=self.line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                response = await client.get(
                    "/query", headers=self._auth_headers()
                )
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["message"], GLOBAL_ERROR_MESSAGE)
            self.assertEqual(payload["error_message"], "upstream exploded")
            self.assertEqual(payload["offers"], [])
        finally:
            store.close()

    async def test_ac4_rejection_is_logged(self) -> None:
        with self.assertLogs("travelbot.api", level="WARNING") as logs:
            response = await self.client.get(
                "/query", headers={"Authorization": "Bearer wrong"}
            )
        self.assertEqual(response.status_code, 401)
        self.assertTrue(any("/query" in line for line in logs.output))

    async def test_docs_and_openapi_are_disabled(self) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 404)

    async def test_query_does_not_send_line_messages(self) -> None:
        await self.client.get("/query", headers=self._auth_headers())
        self.assertEqual(self.line.replies, [])
        self.assertEqual(self.line.pushes, [])


class QueryAuthUnitTests(unittest.TestCase):
    def test_accepts_correct_bearer_token(self) -> None:
        self.assertTrue(_authorized(f"Bearer {TOKEN}", TOKEN))

    def test_scheme_is_case_insensitive(self) -> None:
        self.assertTrue(_authorized(f"bearer {TOKEN}", TOKEN))
        self.assertTrue(_authorized(f"BEARER {TOKEN}", TOKEN))

    def test_rejects_missing_or_wrong_credentials(self) -> None:
        self.assertFalse(_authorized(None, TOKEN))
        self.assertFalse(_authorized("", TOKEN))
        self.assertFalse(_authorized(f"Bearer {TOKEN}x", TOKEN))
        self.assertFalse(_authorized(f"Bearer wrong", TOKEN))
        self.assertFalse(_authorized(TOKEN, TOKEN))
        self.assertFalse(_authorized(f"Basic {TOKEN}", TOKEN))

    def test_tolerates_whitespace_around_token_value(self) -> None:
        self.assertTrue(_authorized(f"Bearer  {TOKEN}", TOKEN))
        self.assertTrue(_authorized(f"Bearer {TOKEN} ", TOKEN))


class QuerySerializationUnitTests(unittest.TestCase):
    def test_serializes_offers_failed_dates_and_messages(self) -> None:
        offer = make_offer(departure_date=date(2027, 2, 8))
        outcome = SearchOutcome(
            status="results",
            offers=(offer,),
            failed_dates=(date(2027, 2, 10),),
        )
        payload = _serialize_outcome(outcome)
        self.assertEqual(payload["status"], "results")
        self.assertEqual(len(payload["offers"]), 1)
        self.assertEqual(payload["failed_dates"], ["2027-02-10"])
        self.assertNotIn("message", payload)
        self.assertNotIn("error_message", payload)
        serialized_offer = payload["offers"][0]
        self.assertEqual(serialized_offer["departure_time"], "08:30:00")
        self.assertEqual(serialized_offer["arrival_time"], "12:00:00")
        self.assertEqual(
            serialized_offer["queried_at"],
            "2026-12-14T09:00:00+08:00",
        )

    def test_no_results_outcome_carries_fixed_message(self) -> None:
        payload = _serialize_outcome(SearchOutcome(status="no_results"))
        self.assertEqual(payload["status"], "no_results")
        self.assertEqual(payload["message"], QUERY_NO_RESULTS_MESSAGE)

    def test_error_outcome_keeps_detail_message(self) -> None:
        payload = _serialize_outcome(
            SearchOutcome(status="error", error_message="boom")
        )
        self.assertEqual(payload["message"], GLOBAL_ERROR_MESSAGE)
        self.assertEqual(payload["error_message"], "boom")

    def test_empty_outcome_serializes_to_empty_collections(self) -> None:
        payload = _serialize_outcome(SearchOutcome(status="quota_exhausted"))
        self.assertEqual(payload["offers"], [])
        self.assertEqual(payload["failed_dates"], [])
        self.assertEqual(payload["message"], QUOTA_EXHAUSTED_MESSAGE)


class QueryConfigTests(unittest.TestCase):
    def test_settings_reads_token_from_env_and_fails_closed(self) -> None:
        from tests.test_config import BASE_CONFIG, write_config

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_config(root, BASE_CONFIG)
            from travelbot.config import load_settings

            settings = load_settings(path, environ={})
            self.assertEqual(settings.query_token, "")

            settings = load_settings(
                path, environ={"HTTP_QUERY_TOKEN": "  env-token  "}
            )
            self.assertEqual(settings.query_token, "env-token")
