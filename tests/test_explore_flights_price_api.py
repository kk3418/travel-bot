from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from travelbot.bot.base import ReplyTarget
from tests.helpers import (
    NOW,
    BlockingProvider,
    FakeFlightProvider,
    FakeLineClient,
    line_recipient,
    make_date_result,
    make_offer,
    make_settings,
    remove_notify_setting,
    seed_notify_setting,
)
from travelbot.api import (
    QUERY_TOKEN_UNCONFIGURED_MESSAGE,
    _authorized,
    _serialize_outcome,
    create_app,
)
from travelbot.serialization import QUERY_NO_RESULTS_MESSAGE
from travelbot.models import SearchOutcome, UserSearchSettings
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
)
from travelbot.store import NotificationStore


TOKEN = "test-query-token-0123456789abcdef"
QUERY_PATH = "/explore-flights-price"
DEFAULT_START = date(2026, 12, 15)
DEFAULT_END = date(2026, 12, 22)
EXPLICIT_START = date(2027, 2, 8)
EXPLICIT_END = date(2027, 2, 13)
LONG_START = date(2027, 1, 1)
LONG_END = date(2027, 3, 1)


def pair_results(
    departure_date: date = DEFAULT_START,
    return_date: date = DEFAULT_END,
    *,
    count: int = 1,
) -> tuple:
    offers = tuple(
        make_offer(
            departure_date=departure_date,
            return_date=return_date,
            total_price_twd=16_780 + index * 100,
        )
        for index in range(count)
    )
    return (
        make_date_result(
            departure_date,
            return_date=return_date,
            offers=offers,
        ),
    )



class ExploreFlightsPriceApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name), query_token=TOKEN, daily_search_limit=10
        )
        self.store = NotificationStore(Path(self.temp_dir.name) / "state.sqlite3")
        self.provider = FakeFlightProvider(results=pair_results())
        self.line = FakeLineClient()
        self.app = create_app(
            self.settings,
            provider=self.provider,
            transport=self.line,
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

    async def test_AC3_AC4_codeshare_airline_fields_pass_through_api(self) -> None:
        offer = make_offer(
            airline="全日空航空",
            airline_code="NH",
            airline_tag="承攬：長榮航空",
        )
        result = make_date_result(
            DEFAULT_START,
            return_date=DEFAULT_END,
            offers=(offer,),
        )
        self.provider.results = (result,)
        response = await self.client.get(
            QUERY_PATH, headers=self._auth_headers()
        )
        self.assertEqual(response.status_code, 200)
        first = response.json()["offers"][0]
        self.assertEqual(first["airline"], "全日空航空")
        self.assertEqual(first["airline_code"], "NH")
        self.assertEqual(first["airline_tag"], "承攬：長榮航空")

    async def test_ac9_default_query_uses_config_and_dynamic_dates(self) -> None:
        response = await self.client.get(QUERY_PATH, headers=self._auth_headers())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(payload["failed_dates"], [])
        self.assertEqual(len(payload["offers"]), 1)
        first = payload["offers"][0]
        self.assertEqual(first["origin"], "TPE")
        self.assertEqual(first["destination"], "FUK")
        self.assertEqual(first["departure_date"], "2026-12-15")
        self.assertEqual(first["return_date"], "2026-12-22")
        self.assertEqual(first["airline_code"], "IT")
        self.assertEqual(first["total_price_twd"], 16780)
        self.assertIn("booking_url", first)
        self.assertIn("queried_at", first)
        plan = self.provider.plans[0]
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, DEFAULT_END)
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.airlines, ())
        self.assertFalse(hasattr(plan, "trip_days"))

    async def test_ac1_results_status_has_no_message_field(self) -> None:
        response = await self.client.get(QUERY_PATH, headers=self._auth_headers())
        self.assertNotIn("message", response.json())

    async def test_ac2_second_query_reuses_cache_and_quota(self) -> None:
        first = await self.client.get(QUERY_PATH, headers=self._auth_headers())
        second = await self.client.get(QUERY_PATH, headers=self._auth_headers())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.content, second.content)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_ac9_parameters_override_config_and_share_cache_by_effective_key(
        self,
    ) -> None:
        explicit_end = date(2027, 2, 21)
        self.provider.results = pair_results(EXPLICIT_START, explicit_end)
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "destination": " kix ",
                "date_start": "2027-02-08",
                "date_end": "2027-02-21",
                "airlines": " ci, BR,jl ",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(len(payload["offers"]), 1)
        self.assertEqual(payload["offers"][0]["departure_date"], "2027-02-08")
        self.assertEqual(payload["offers"][0]["return_date"], "2027-02-21")
        plan = self.provider.plans[0]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.date_start, EXPLICIT_START)
        self.assertEqual(plan.date_end, explicit_end)
        self.assertEqual(plan.airlines, ("BR", "CI", "JL"))
        self.assertEqual(self.settings.destination, "FUK")
        self.assertFalse(hasattr(self.settings, "airlines"))

        second = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "destination": "KIX",
                "date_start": "2027-02-08",
                "date_end": "2027-02-21",
                "airlines": "br,ci,jl, CI",
            },
        )
        self.assertEqual(response.content, second.content)
        self.assertEqual(len(self.provider.plans), 1)

        default_response = await self.client.get(
            QUERY_PATH, headers=self._auth_headers()
        )
        self.assertEqual(default_response.status_code, 200)
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.provider.plans[1].airlines, ())

    async def test_AC10_unrestricted_and_restricted_cache_keys_are_distinct(
        self,
    ) -> None:
        unrestricted = await self.client.get(
            QUERY_PATH, headers=self._auth_headers()
        )
        restricted = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"airlines": "BR,CI"},
        )
        self.assertEqual(unrestricted.status_code, 200)
        self.assertEqual(restricted.status_code, 200)
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.provider.plans[0].airlines, ())
        self.assertEqual(self.provider.plans[1].airlines, ("BR", "CI"))
        again_unrestricted = await self.client.get(
            QUERY_PATH, headers=self._auth_headers()
        )
        again_restricted = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"airlines": "ci,br,CI"},
        )
        self.assertEqual(again_unrestricted.content, unrestricted.content)
        self.assertEqual(again_restricted.content, restricted.content)
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_ac9_partial_parameters_fallback_independently(self) -> None:
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"destination": "kix"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[0]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, DEFAULT_END)
        self.assertEqual(plan.airlines, ())

        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"airlines": " ci "},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[1]
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, DEFAULT_END)
        self.assertEqual(plan.airlines, ("CI",))

        explicit_end = date(2027, 2, 21)
        self.provider.results = pair_results(DEFAULT_START, explicit_end)
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"date_end": "2027-02-21"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[2]
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, explicit_end)
        self.assertEqual(plan.airlines, ())

    async def test_ac10_partial_date_params_fallback_then_validate(self) -> None:
        for params in (
            {"date_start": "2027-02-08"},
            {"date_end": "2026-12-14"},
        ):
            with self.subTest(params=params):
                response = await self.client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params=params,
                )
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"], "invalid_query_parameters")
                self.assertEqual(body["field"], "date_start")
                self.assertTrue(body["message"])
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

        explicit_end = date(2027, 2, 21)
        self.provider.results = pair_results(DEFAULT_START, explicit_end)
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"date_end": "2027-02-21"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[0]
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, explicit_end)

        explicit_start = date(2026, 12, 20)
        self.provider.results = pair_results(explicit_start, DEFAULT_END)
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"date_start": "2026-12-20"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[1]
        self.assertEqual(plan.date_start, explicit_start)
        self.assertEqual(plan.date_end, DEFAULT_END)

    async def test_ac10_invalid_parameters_return_400_without_side_effects(
        self,
    ) -> None:
        invalid_params = (
            ({"destination": "TPE"}, "destination"),
            ({"destination": "FU"}, "destination"),
            ({"destination": "fu1"}, "destination"),
            ({"airlines": ""}, "airlines"),
            ({"airlines": " "}, "airlines"),
            ({"airlines": "CI,"}, "airlines"),
            ({"airlines": ",CI"}, "airlines"),
            ({"airlines": "CI,,BR"}, "airlines"),
            ({"airlines": "C"}, "airlines"),
            ({"airlines": "CAL"}, "airlines"),
            ({"airlines": "C1X"}, "airlines"),
            ({"airlines": "!!"}, "airlines"),
            (
                {"date_start": "2027-02-09", "date_end": "2027-02-08"},
                "date_start",
            ),
            (
                {"date_start": "2026-12-13", "date_end": "2026-12-20"},
                "date_start",
            ),
            ({"date_start": "2027-2-8"}, "date_start"),
            ({"date_start": "2027-02-30"}, "date_start"),
            ({"date_end": "20270221"}, "date_end"),
            ({"date_end": "2027-13-01"}, "date_end"),
            (
                {
                    "date_start": "2027-02-08",
                    "date_end": "2027-02-13",
                    "trip_days": "3",
                    "destination": "TPE",
                },
                "destination",
            ),
            (
                {
                    "date_start": "2026-12-13",
                    "date_end": "2026-12-20",
                    "trip_days": "6",
                },
                "date_start",
            ),
        )
        for params, field in invalid_params:
            with self.subTest(params=params):
                response = await self.client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params=params,
                )
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"], "invalid_query_parameters")
                self.assertEqual(body["field"], field)
                self.assertTrue(body["message"])
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC_A16_trip_days_is_ignored(self) -> None:
        self.provider.results = pair_results(EXPLICIT_START, EXPLICIT_END)
        first = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
                "trip_days": "7",
            },
        )
        self.assertEqual(first.status_code, 200)
        payload = first.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(len(payload["offers"]), 1)
        plan = self.provider.plans[0]
        self.assertEqual(plan.date_start, EXPLICIT_START)
        self.assertEqual(plan.date_end, EXPLICIT_END)
        self.assertFalse(hasattr(plan, "trip_days"))

        for trip_days in ("6", "1", "15", "abc", "1.5", "+6"):
            with self.subTest(trip_days=trip_days):
                response = await self.client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={
                        "date_start": "2027-02-08",
                        "date_end": "2027-02-13",
                        "trip_days": trip_days,
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, first.content)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        self.provider.results = pair_results()
        default_response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"trip_days": "abc"},
        )
        self.assertEqual(default_response.status_code, 200)
        self.assertEqual(default_response.json()["status"], "results")
        plan = self.provider.plans[1]
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, DEFAULT_END)
        self.assertFalse(hasattr(plan, "trip_days"))

    async def test_AC_A15_long_range_and_airlines_override_normalization(
        self,
    ) -> None:
        self.provider.results = pair_results(LONG_START, LONG_END)
        saved = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            airlines=("CI",),
        )
        self.store.save_user_search_settings("line:U-1", saved, NOW)
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-01-01",
                "date_end": "2027-03-01",
                "airlines": " ci, BR,jl ",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(payload["offers"][0]["departure_date"], "2027-01-01")
        self.assertEqual(payload["offers"][0]["return_date"], "2027-03-01")
        plan = self.provider.plans[0]
        self.assertEqual(plan.date_start, LONG_START)
        self.assertEqual(plan.date_end, LONG_END)
        self.assertEqual(plan.airlines, ("BR", "CI", "JL"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"), saved
        )
        self.assertFalse(hasattr(self.settings, "airlines"))

        second = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-01-01",
                "date_end": "2027-03-01",
                "airlines": "JL, ci, BR, ci",
            },
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(response.content, second.content)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        third = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-01-01",
                "date_end": "2027-03-01",
                "airlines": "CI",
            },
        )
        self.assertEqual(third.status_code, 200)
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.provider.plans[1].airlines, ("CI",))
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_AC_A15_invalid_airlines_return_400_field_airlines(
        self,
    ) -> None:
        for value in (
            "",
            " ",
            "CI,",
            ",CI",
            "CI,,BR",
            "C",
            "CAL",
            "C1X",
            "!!",
            "CI,??",
        ):
            with self.subTest(value=value):
                response = await self.client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={"airlines": value},
                )
                self.assertEqual(response.status_code, 400)
                body = response.json()
                self.assertEqual(body["error"], "invalid_query_parameters")
                self.assertEqual(body["field"], "airlines")
                self.assertTrue(body["message"])
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC_A16_same_day_and_destination_validation(self) -> None:
        self.provider.results = (
            make_date_result(
                EXPLICIT_START,
                return_date=EXPLICIT_START,
                offers=(
                    make_offer(
                        destination="KIX",
                        departure_date=EXPLICIT_START,
                        return_date=EXPLICIT_START,
                    ),
                ),
            ),
        )
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "destination": " kix ",
                "date_start": "2027-02-08",
                "date_end": "2027-02-08",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        offer = payload["offers"][0]
        self.assertEqual(offer["destination"], "KIX")
        self.assertEqual(offer["departure_date"], "2027-02-08")
        self.assertEqual(offer["return_date"], "2027-02-08")
        plan = self.provider.plans[0]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.date_start, EXPLICIT_START)
        self.assertEqual(plan.date_end, EXPLICIT_START)

    async def test_AC_A17_offers_capped_sorted_fields_and_cache_airlines(
        self,
    ) -> None:
        prices = [30_000 - index * 700 for index in range(23)]
        offers = tuple(
            make_offer(
                departure_date=EXPLICIT_START,
                return_date=EXPLICIT_END,
                total_price_twd=price,
                airline_code=f"X{index:01d}"[:2],
            )
            for index, price in enumerate(prices)
        )
        self.provider.results = (
            make_date_result(
                EXPLICIT_START,
                return_date=EXPLICIT_END,
                offers=offers,
            ),
        )
        expected_prices = sorted(prices)[:25]
        first = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
                "airlines": "BR,CI",
            },
        )
        self.assertEqual(first.status_code, 200)
        payload = first.json()
        self.assertEqual(payload["status"], "results")
        self.assertNotIn("message", payload)
        self.assertEqual(payload["failed_dates"], [])
        self.assertEqual(len(payload["offers"]), 23)
        self.assertEqual(
            [offer["total_price_twd"] for offer in payload["offers"]],
            expected_prices,
        )
        expected_fields = {
            "origin",
            "destination",
            "departure_date",
            "return_date",
            "airline",
            "airline_code",
            "airline_tag",
            "departure_time",
            "arrival_time",
            "duration_minutes",
            "return_departure_time",
            "return_arrival_time",
            "return_duration_minutes",
            "total_price_twd",
            "stops",
            "booking_url",
            "source",
            "queried_at",
        }
        for offer in payload["offers"]:
            self.assertEqual(set(offer.keys()), expected_fields)
            self.assertEqual(offer["origin"], "TPE")
            self.assertEqual(offer["destination"], "FUK")
            self.assertEqual(offer["departure_date"], "2027-02-08")
            self.assertEqual(offer["return_date"], "2027-02-13")
            self.assertTrue(offer["booking_url"])
            self.assertEqual(offer["stops"], 0)
            self.assertEqual(offer["airline_tag"], "")
            self.assertIsNone(offer["return_departure_time"])
            self.assertIsNone(offer["return_arrival_time"])
            self.assertIsNone(offer["return_duration_minutes"])
            self.assertEqual(offer["queried_at"], "2026-12-14T09:00:00+08:00")
        plan = self.provider.plans[0]
        self.assertEqual(plan.date_start, EXPLICIT_START)
        self.assertEqual(plan.date_end, EXPLICIT_END)
        self.assertEqual(plan.airlines, ("BR", "CI"))
        self.assertFalse(hasattr(plan, "trip_days"))

        second = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
                "airlines": "ci, br,CI",
                "trip_days": "6",
            },
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.content, second.content)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        third = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
                "airlines": "BR,CI,JL",
            },
        )
        self.assertEqual(third.status_code, 200)
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.provider.plans[1].airlines, ("BR", "CI", "JL"))
        self.assertEqual(self.store.search_count(NOW.date()), 2)

        fourth = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
                "airlines": "CI,BR",
            },
        )
        self.assertEqual(fourth.status_code, 200)
        self.assertEqual(first.content, fourth.content)
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_AC_A17_failed_date_keeps_error_contract_and_failed_dates_field(
        self,
    ) -> None:
        self.provider.results = (
            make_date_result(
                EXPLICIT_START,
                return_date=EXPLICIT_END,
                status="error",
                error_message="blocked",
            ),
        )
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["offers"], [])
        self.assertEqual(payload["failed_dates"], ["2027-02-08"])
        self.assertEqual(payload["message"], GLOBAL_ERROR_MESSAGE)
        self.assertEqual(
            date.fromisoformat(payload["failed_dates"][0]),
            EXPLICIT_START,
        )
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_ac3_quota_exhausted_returns_status_without_search(self) -> None:
        for _ in range(10):
            self.assertEqual(
                self.store.claim_search(
                    NOW.date(), NOW, daily_limit=self.settings.daily_search_limit
                ),
                "claimed",
            )
        response = await self.client.get(QUERY_PATH, headers=self._auth_headers())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "quota_exhausted")
        self.assertEqual(payload["message"], QUOTA_EXHAUSTED_MESSAGE)
        self.assertEqual(payload["offers"], [])
        self.assertEqual(len(self.provider.plans), 0)

    async def test_AC9_rate_limited_returns_429_and_cache_still_works(self) -> None:
        settings = make_settings(
            Path(self.temp_dir.name),
            query_token=TOKEN,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        store = NotificationStore(":memory:")
        provider = FakeFlightProvider(
            results=pair_results(EXPLICIT_START, date(2027, 2, 21))
        )
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                first = await client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={
                        "destination": "kix",
                        "date_start": "2027-02-08",
                        "date_end": "2027-02-21",
                    },
                )
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first.json()["status"], "results")
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(store.search_count(NOW.date()), 1)

                limited = await client.get(
                    QUERY_PATH, headers=self._auth_headers()
                )
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(
                    limited.json(),
                    {
                        "error": "rate_limited",
                        "message": RATE_LIMITED_MESSAGE,
                    },
                )
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(store.search_count(NOW.date()), 1)
                self.assertEqual(store.recent_search_count(NOW, 60), 1)

                cached = await client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={
                        "destination": "KIX",
                        "date_start": "2027-02-08",
                        "date_end": "2027-02-21",
                    },
                )
                self.assertEqual(cached.status_code, 200)
                self.assertEqual(cached.json()["status"], "results")
                self.assertEqual(cached.content, first.content)
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(store.search_count(NOW.date()), 1)
                self.assertEqual(line.replies, [])
                self.assertEqual(line.pushes, [])
        finally:
            store.close()

    async def test_AC9_rate_limit_preserves_auth_validation_and_quota_contracts(
        self,
    ) -> None:
        settings = make_settings(
            Path(self.temp_dir.name),
            query_token=TOKEN,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
            daily_search_limit=1,
        )
        store = NotificationStore(":memory:")
        provider = FakeFlightProvider(results=pair_results())
        app = create_app(
            settings,
            provider=provider,
            transport=FakeLineClient(),
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                for headers, params, expected in (
                    ({}, None, 401),
                    (
                        self._auth_headers(),
                        {"airlines": ""},
                        400,
                    ),
                ):
                    response = await client.get(
                        QUERY_PATH, headers=headers, params=params
                    )
                    self.assertEqual(response.status_code, expected)
                self.assertEqual(store.search_count(NOW.date()), 0)
                self.assertEqual(store.recent_search_count(NOW, 60), 0)

                first = await client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={"destination": "kix"},
                )
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first.json()["status"], "results")

                # Auth and validation still take precedence after the limit.
                unauthorized = await client.get(QUERY_PATH)
                self.assertEqual(unauthorized.status_code, 401)
                invalid = await client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={"airlines": ""},
                )
                self.assertEqual(invalid.status_code, 400)

                # Daily quota exhaustion takes precedence over the short limit.
                exhausted = await client.get(
                    QUERY_PATH, headers=self._auth_headers()
                )
                self.assertEqual(exhausted.status_code, 200)
                payload = exhausted.json()
                self.assertEqual(payload["status"], "quota_exhausted")
                self.assertEqual(payload["message"], QUOTA_EXHAUSTED_MESSAGE)
                self.assertEqual(len(provider.plans), 1)
        finally:
            store.close()

    async def test_AC9_http_search_counts_toward_global_chat_limit(self) -> None:
        settings = make_settings(
            Path(self.temp_dir.name),
            query_token=TOKEN,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        store = NotificationStore(":memory:")
        provider = FakeFlightProvider(results=pair_results())
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={"destination": "kix"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(provider.plans), 1)

            service = app.state.service
            await service.handle_immediate_query(
                ReplyTarget("chat-reply"), line_recipient("U-a")
            )
            self.assertEqual(len(line.reply_requests), 1)
            self.assertEqual(
                line.reply_requests[0][1][0].text, RATE_LIMITED_MESSAGE
            )
            self.assertEqual(line.push_requests, [])
            self.assertEqual(len(provider.plans), 1)
            self.assertEqual(store.search_count(NOW.date()), 1)
        finally:
            store.close()

    async def test_ac4_missing_or_wrong_token_is_unauthorized(self) -> None:
        for headers in (
            {},
            {"Authorization": "Bearer wrong-token"},
            {"Authorization": TOKEN},
            {"Authorization": f"Basic {TOKEN}"},
            {"Authorization": "Bearer "},
        ):
            with self.subTest(headers=headers):
                response = await self.client.get(QUERY_PATH, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})
        self.assertEqual(len(self.provider.plans), 0)

    async def test_ac10_auth_precedes_parameter_validation(self) -> None:
        response = await self.client.get(
            QUERY_PATH,
            params={"airlines": "", "destination": "TPE", "date_start": "bad"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthorized"})

    async def test_ac5_unconfigured_token_fails_closed(self) -> None:
        settings = make_settings(Path(self.temp_dir.name), query_token="")
        app = create_app(
            settings,
            provider=self.provider,
            transport=self.line,
            store=self.store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get(
                QUERY_PATH,
                headers={"Authorization": f"Bearer {TOKEN}"},
                params={"airlines": ""},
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
            transport=self.line,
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
                    QUERY_PATH, headers=self._auth_headers()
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
            transport=self.line,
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
                    QUERY_PATH, headers=self._auth_headers()
                )
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["message"], GLOBAL_ERROR_MESSAGE)
            self.assertEqual(payload["error_message"], "upstream exploded")
            self.assertEqual(payload["offers"], [])
        finally:
            store.close()

    async def test_old_query_endpoint_is_removed(self) -> None:
        response = await self.client.get("/query", headers=self._auth_headers())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_docs_and_openapi_are_disabled(self) -> None:
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 404)

    async def test_query_does_not_read_user_settings_or_send_line_messages(
        self,
    ) -> None:
        saved = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            airlines=("9C",),
            max_stops=0,
        )
        self.store.save_user_search_settings("line:U-allowed", saved, NOW)
        seed_notify_setting(
            self.store, "line:U-allowed", "09:00", NOW.date(), NOW
        )
        response = await self.client.get(QUERY_PATH, headers=self._auth_headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[0]
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.date_start, DEFAULT_START)
        self.assertEqual(plan.date_end, DEFAULT_END)
        self.assertEqual(plan.airlines, ())
        self.assertIsNone(plan.max_stops)
        self.assertNotIn("9C", plan.airlines)
        self.assertEqual(self.line.replies, [])
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"), saved
        )
        self.assertTrue(
            self.store.get_notify_setting("line:U-allowed").enabled
        )

    async def test_notify_settings_do_not_change_api_contract_or_push(
        self,
    ) -> None:
        seed_notify_setting(
            self.store, "line:U-allowed", "09:00", date(2026, 12, 14), NOW
        )
        response = await self.client.get(
            QUERY_PATH, headers=self._auth_headers()
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(payload["failed_dates"], [])
        self.assertEqual(
            set(payload),
            {"status", "offers", "failed_dates"},
        )
        self.assertTrue(
            self.store.get_notify_setting("line:U-allowed").enabled
        )
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.line.replies, [])
        self.assertEqual(len(self.provider.plans), 1)

        remove_notify_setting(self.store, "line:U-allowed")
        second = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"destination": "kix"},
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "results")
        self.assertEqual(len(self.provider.plans), 2)
        self.assertFalse(
            self.store.get_notify_setting("line:U-allowed").enabled
        )
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.line.replies, [])
        self.assertFalse(hasattr(self.settings, "daily_at"))

    async def test_api_and_line_share_cache_and_quota_for_same_criteria(
        self,
    ) -> None:
        explicit_end = date(2027, 2, 21)
        self.provider.results = pair_results(EXPLICIT_START, explicit_end)
        service = self.app.state.service
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "destination": "kix",
                "date_start": "2027-02-08",
                "date_end": "2027-02-21",
                "airlines": "BR,CI",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        self.assertEqual(len(self.provider.plans), 1)

        self.store.save_user_search_settings(
            "line:U-allowed",
            UserSearchSettings(
                destination="KIX",
                date_start=EXPLICIT_START,
                date_end=explicit_end,
                airlines=("CI", "BR"),
            ),
            NOW,
        )
        outcome = await service.search(
            manual=True, criteria=service.effective_criteria(line_recipient("U-allowed"))
        )
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)


    async def test_AC2_AC4_omitted_or_blank_max_stops_is_unrestricted(self) -> None:
        omitted = await self.client.get(
            QUERY_PATH, headers=self._auth_headers()
        )
        self.assertEqual(omitted.status_code, 200)
        self.assertIsNone(self.provider.plans[-1].max_stops)
        blank = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"max_stops": "   "},
        )
        self.assertEqual(blank.status_code, 200)
        self.assertEqual(blank.content, omitted.content)
        self.assertEqual(self.provider.max_stops_calls, [None])
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_AC3_AC4_max_stops_values_are_parsed_and_cached_separately(
        self,
    ) -> None:
        for value in ("0", " 1 ", "2"):
            response = await self.client.get(
                QUERY_PATH,
                headers=self._auth_headers(),
                params={"max_stops": value},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                self.provider.plans[-1].max_stops, int(value.strip())
            )
        self.assertEqual(self.provider.max_stops_calls, [0, 1, 2])
        self.assertEqual(self.store.search_count(NOW.date()), 3)
        repeat = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={"max_stops": "1"},
        )
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(self.provider.max_stops_calls, [0, 1, 2])
        self.assertEqual(self.store.search_count(NOW.date()), 3)

    async def test_AC4_invalid_max_stops_returns_400_without_provider_or_quota(
        self,
    ) -> None:
        for value in ("3", "-1", "abc", "1.5", "01", "+1", "1 2"):
            with self.subTest(value=value):
                response = await self.client.get(
                    QUERY_PATH,
                    headers=self._auth_headers(),
                    params={"max_stops": value},
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json()["error"], "invalid_query_parameters"
                )
                self.assertEqual(response.json()["field"], "max_stops")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)


    async def test_AC1_API_caps_results_at_twenty_five(self) -> None:
        offers = tuple(
            make_offer(
                departure_date=EXPLICIT_START,
                return_date=EXPLICIT_END,
                total_price_twd=1000 + index,
            )
            for index in range(30)
        )
        self.provider.results = (
            make_date_result(
                EXPLICIT_START,
                return_date=EXPLICIT_END,
                offers=offers,
            ),
        )
        response = await self.client.get(
            QUERY_PATH,
            headers=self._auth_headers(),
            params={
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["offers"]), 25)
        self.assertEqual(
            [offer["total_price_twd"] for offer in payload["offers"]],
            list(range(1000, 1025)),
        )


class ExploreFlightsPriceCrossMidnightTests(unittest.IsolatedAsyncioTestCase):
    async def test_ac6_default_dates_are_recomputed_after_lock_wait_crosses_midnight(
        self,
    ) -> None:
        # First call parks until released and returns no-results; the
        # retried call after midnight returns immediately.
        provider = BlockingProvider(
            lambda criteria: (
                make_date_result(criteria.date_start, status="no_results"),
            )
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = make_settings(root, query_token=TOKEN)
            store = NotificationStore(root / "state.sqlite3")
            provider = BlockingProvider()
            clock = [
                datetime(
                    2026, 12, 14, 23, 59, 50, tzinfo=ZoneInfo("Asia/Taipei")
                )
            ]
            app = create_app(
                settings,
                provider=provider,  # type: ignore[arg-type]
                transport=FakeLineClient(),
                store=store,
                start_scheduler=False,
                clock=lambda: clock[0],
            )
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    service = app.state.service
                    first = asyncio.create_task(service.search())
                    await asyncio.wait_for(provider.started.wait(), timeout=1)
                    response_task = asyncio.create_task(
                        client.get(
                            QUERY_PATH,
                            headers={"Authorization": f"Bearer {TOKEN}"},
                        )
                    )
                    for _ in range(50):
                        if service._search_lock._waiters:
                            break
                        await asyncio.sleep(0)
                    self.assertTrue(service._search_lock._waiters)
                    clock[0] = datetime(
                        2026,
                        12,
                        15,
                        0,
                        0,
                        10,
                        tzinfo=ZoneInfo("Asia/Taipei"),
                    )
                    provider.release.set()
                    await asyncio.wait_for(first, timeout=2)
                    response = await asyncio.wait_for(
                        response_task, timeout=2
                    )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "no_results")
                # ADD-2: no provider-retry after a midnight crossing. The
                # first request makes exactly one call with its old-day
                # criteria; the waiting request re-resolves the new day before
                # calling the provider once.
                self.assertEqual(len(provider.plans), 2)
                self.assertEqual(
                    [plan.date_start for plan in provider.plans],
                    [date(2026, 12, 15), date(2026, 12, 16)],
                )
                self.assertEqual(
                    [plan.date_end for plan in provider.plans],
                    [date(2026, 12, 22), date(2026, 12, 23)],
                )
                self.assertEqual(
                    [plan.max_stops for plan in provider.plans], [None, None]
                )
                self.assertEqual(store.search_count(date(2026, 12, 14)), 1)
                self.assertEqual(store.search_count(date(2026, 12, 15)), 1)
            finally:
                store.close()


class ExploreFlightsPriceAuthUnitTests(unittest.TestCase):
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


class ExploreFlightsPriceSerializationUnitTests(unittest.TestCase):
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
        self.assertIsNone(serialized_offer["return_departure_time"])
        self.assertIsNone(serialized_offer["return_arrival_time"])
        self.assertIsNone(serialized_offer["return_duration_minutes"])
        self.assertEqual(serialized_offer["stops"], 0)
        self.assertEqual(
            serialized_offer["queried_at"],
            "2026-12-14T09:00:00+08:00",
        )

    def test_serializes_return_times_additively_as_hh_mm_ss(self) -> None:
        offer = make_offer(
            return_departure_time=time(14, 0),
            return_arrival_time=time(16, 0),
            return_duration_minutes=120,
        )
        payload = _serialize_outcome(
            SearchOutcome(status="results", offers=(offer,))
        )
        serialized_offer = payload["offers"][0]
        self.assertEqual(serialized_offer["departure_time"], "08:30:00")
        self.assertEqual(serialized_offer["arrival_time"], "12:00:00")
        self.assertEqual(serialized_offer["return_departure_time"], "14:00:00")
        self.assertEqual(serialized_offer["return_arrival_time"], "16:00:00")
        self.assertEqual(serialized_offer["return_duration_minutes"], 120)

    def test_serializes_transfer_stops_additively(self) -> None:
        payload = _serialize_outcome(
            SearchOutcome(
                status="results",
                offers=(make_offer(stops=1),),
            )
        )
        self.assertEqual(payload["offers"][0]["stops"], 1)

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


class ExploreFlightsPriceConfigTests(unittest.TestCase):
    def test_settings_reads_token_from_env_and_fails_closed(self) -> None:
        from tests.test_config import BASE_CONFIG, write_config

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = write_config(root, BASE_CONFIG)
            from travelbot.config import load_settings

            settings = load_settings(
                path,
                environ={
                    "PUBLIC_BASE_URL": "https://line-settings.example.test"
                },
            )
            self.assertEqual(settings.query_token, "")

            settings = load_settings(
                path,
                environ={
                    "PUBLIC_BASE_URL": "https://line-settings.example.test",
                    "HTTP_QUERY_TOKEN": "  env-token  ",
                },
            )
            self.assertEqual(settings.query_token, "env-token")


if __name__ == "__main__":
    unittest.main()
