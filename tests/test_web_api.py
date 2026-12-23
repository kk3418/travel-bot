from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
import unittest.mock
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
from travelbot.api import create_app
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.texts import (
    GLOBAL_ERROR_MESSAGE,
    LINE_WELCOME_MESSAGE_TEMPLATE,
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
)
from travelbot.criteria import SearchValidationError
from travelbot.models import UserSearchSettings
from travelbot.store import NotificationStore

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
TODAY = NOW.date()
DEFAULT_START = TODAY + timedelta(days=1)
DEFAULT_END = DEFAULT_START + timedelta(days=7)
QUERY_TOKEN = "test-query-token-0123456789abcdef"


def default_results(*, offers=None, count: int = 2):
    if offers is None:
        offers = tuple(
            make_offer(
                departure_date=DEFAULT_START,
                return_date=DEFAULT_END,
                total_price_twd=15000 + index * 1000,
            )
            for index in reversed(range(count))
        )
    return (
        make_date_result(
            DEFAULT_START,
            return_date=DEFAULT_END,
            offers=tuple(offers),
        ),
    )


class LineWebApiTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.current = NOW
        self.settings = make_settings(
            Path(self.temp_dir.name),
            query_token=QUERY_TOKEN,
            daily_search_limit=10,
        )
        self.store = NotificationStore(
            Path(self.temp_dir.name) / "state.sqlite3"
        )
        self.provider = FakeFlightProvider(default_results())
        self.line = FakeLineClient()
        self.app = create_app(
            self.settings,
            provider=self.provider,
            transport=self.line,
            store=self.store,
            start_scheduler=False,
            clock=lambda: self.current,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.store.close()
        self.temp_dir.cleanup()

    def issue_short_token(
        self, user_id: str = "U-user", *, now: datetime | None = None
    ) -> str:
        return self.app.state.service.web_auth.issue_short_token(
            f"line:{user_id}", now=now or self.current
        )

    async def long_token(
        self, user_id: str = "U-user", *, now: datetime | None = None
    ) -> str:
        short = self.issue_short_token(user_id, now=now or self.current)
        response = await self.client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["token"]

    def bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def _wait_for(self, predicate, *, timeout: float = 2.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail("Timed out waiting for webhook behavior condition.")
            await asyncio.sleep(0.01)


class LineWebAuthApiTests(LineWebApiTestBase):
    async def test_AC11_exchange_contract_and_short_token_reuse(self) -> None:
        short = self.issue_short_token()
        response = await self.client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["token_type"], "Bearer")
        self.assertEqual(
            payload["expires_at"],
            (self.current + timedelta(days=7)).isoformat(),
        )
        self.assertGreaterEqual(len(payload["token"]), 32)
        self.assertNotEqual(payload["token"], short)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")

        reused = await self.client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(reused.status_code, 401)
        self.assertEqual(reused.json(), {"error": "invalid_token"})

    async def test_AC11_exchange_rejects_malformed_echoes_and_expired(self) -> None:
        malformed = await self.client.post(
            "/api/line-web/token/exchange", content=b"not json"
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json(), {"error": "invalid_request"})

        echoed = await self.client.post(
            "/api/line-web/token/exchange",
            json={"token": ["SECRET-TOKEN-MARKER"]},
        )
        self.assertEqual(echoed.status_code, 400)
        self.assertNotIn("SECRET-TOKEN-MARKER", echoed.text)

        expired = self.issue_short_token()
        self.current = NOW + timedelta(minutes=10)
        response = await self.client.post(
            "/api/line-web/token/exchange", json={"token": expired}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "invalid_token"})

        forged = await self.client.post(
            "/api/line-web/token/exchange", json={"token": "forged-token"}
        )
        self.assertEqual(forged.status_code, 401)

    async def test_AC8_service_settings_urls_use_fresh_exchangeable_short_tokens(
        self,
    ) -> None:
        url1 = self.app.state.service.line_settings_url("U-fresh")
        url2 = self.app.state.service.line_settings_url("U-fresh")
        self.assertTrue(
            url1.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        self.assertNotEqual(url1, url2)
        tokens = []
        for url in (url1, url2):
            short = url.split("#token=", 1)[1]
            exchanged = await self.client.post(
                "/api/line-web/token/exchange", json={"token": short}
            )
            self.assertEqual(exchanged.status_code, 200)
            tokens.append(exchanged.json()["token"])
        self.assertEqual(len(set(tokens)), 2)
        for token in tokens:
            response = await self.client.get(
                "/api/line-web/settings", headers=self.bearer(token)
            )
            self.assertEqual(response.status_code, 200)

    async def test_AC12_long_token_expiry_7_days_and_restart_not_applicable(self) -> None:
        long_token = await self.long_token()
        self.current = NOW + timedelta(days=7) - timedelta(seconds=1)
        self.assertEqual(
            (await self.client.get(
                "/api/line-web/settings", headers=self.bearer(long_token)
            )).status_code,
            200,
        )
        self.current = NOW + timedelta(days=7)
        expired = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(long_token)
        )
        self.assertEqual(expired.status_code, 401)
        self.assertEqual(expired.json(), {"error": "unauthorized"})

    async def test_AC12_auth_required_and_existing_tokens_do_not_cross(self) -> None:
        response = await self.client.get("/api/line-web/settings")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthorized"})
        self.assertNotIn("destination", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

        for headers in (
            {"Authorization": f"Bearer {QUERY_TOKEN}"},
            {"Authorization": "Bearer forged"},
            {"Authorization": "Basic abc"},
            {"Authorization": "Bearer "},
        ):
            with self.subTest(headers=headers):
                rejected = await self.client.get(
                    "/api/line-web/settings", headers=headers
                )
                self.assertEqual(rejected.status_code, 401)
                self.assertEqual(rejected.json(), {"error": "unauthorized"})

        web_token = await self.long_token()
        existing = await self.client.get(
            "/explore-flights-price", headers=self.bearer(web_token)
        )
        self.assertEqual(existing.status_code, 401)
        self.assertEqual(self.provider.plans, [])

        valid = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(web_token)
        )
        self.assertEqual(valid.status_code, 200)

    async def test_AC12_token_only_acts_for_its_own_line_user(self) -> None:
        token_a = await self.long_token("U-a")
        token_b = await self.long_token("U-b")
        response = await self.client.put(
            "/api/line-web/settings/destination",
            headers=self.bearer(token_a),
            json={"destination": "KIX"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["destination"], "KIX")

        a = await self.client.get(
            "/api/line-web/settings?user_id=line:U-b",
            headers=self.bearer(token_a),
        )
        self.assertEqual(a.status_code, 200)
        self.assertEqual(a.json()["destination"], "KIX")
        b = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(token_b)
        )
        self.assertEqual(b.status_code, 200)
        self.assertEqual(b.json()["destination"], "FUK")

        await self.client.put(
            "/api/line-web/settings/destination",
            headers=self.bearer(token_a),
            json={"destination": "NRT"},
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b").destination,
            None,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "NRT"
        )


class LineWebSettingsApiTests(LineWebApiTestBase):
    async def test_AC1_GET_settings_effective_defaults_and_catalogs(self) -> None:
        token = await self.long_token()
        response = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["origin"], "TPE")
        self.assertEqual(data["destination"], "FUK")
        self.assertEqual(data["date_start"], DEFAULT_START.isoformat())
        self.assertEqual(data["date_end"], DEFAULT_END.isoformat())
        self.assertEqual(
            data["airlines"],
            sorted(self.settings.airlines),
        )
        self.assertEqual(data["notify"], {"enabled": False, "time": None})
        self.assertEqual(data["today"], TODAY.isoformat())
        self.assertEqual(
            data["date_bounds"],
            {
                "start_min": TODAY.isoformat(),
                "start_max": (TODAY + timedelta(days=180)).isoformat(),
                "return_max_offset_days": 30,
            },
        )
        airports = {entry["code"]: entry for entry in data["airports"]}
        self.assertEqual(airports["FUK"]["zh"], "福岡機場")
        self.assertEqual(airports["FCO"]["en"], "Leonardo da Vinci–Fiumicino Airport")
        airlines = {entry["code"]: entry for entry in data["airlines_catalog"]}
        self.assertEqual(airlines["CI"]["zh"], "中華航空")
        self.assertIsNone(airlines["U2"]["zh"])
        self.assertEqual(airlines["U2"]["en"], "easyJet")

    async def test_AC1_existing_overrides_outside_dropdown_range_are_displayed(
        self,
    ) -> None:
        token = await self.long_token()
        self.store.save_user_search_settings(
            "line:U-user",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2028, 1, 1),
                date_end=date(2028, 1, 10),
                airlines=("ZZ", "CI"),
            ),
            NOW,
        )
        self.store.save_notify_setting(
            "line:U-user", "10:30", TODAY, NOW
        )
        response = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["destination"], "KIX")
        self.assertEqual(data["date_start"], "2028-01-01")
        self.assertEqual(data["date_end"], "2028-01-10")
        self.assertEqual(data["airlines"], ["CI", "ZZ"])
        self.assertEqual(
            data["notify"], {"enabled": True, "time": "10:30"}
        )

    async def test_AC3_destination_update_normalizes_validates_and_persists(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        response = await self.client.put(
            "/api/line-web/settings/destination",
            headers=headers,
            json={"destination": " kix "},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["destination"], "KIX")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user").destination,
            "KIX",
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

        for body in (
            {"destination": "XX"},
            {"destination": "TPE"},
            {"destination": 123},
            {"destination": "FUK "},
        ):
            with self.subTest(body=body):
                invalid = await self.client.put(
                    "/api/line-web/settings/destination",
                    headers=headers,
                    json=body,
                )
                if body["destination"] == "FUK ":
                    self.assertEqual(invalid.status_code, 200)
                    self.assertEqual(invalid.json()["destination"], "FUK")
                else:
                    self.assertEqual(invalid.status_code, 400)
                    self.assertEqual(invalid.json()["error"], "invalid_request")
                    self.assertEqual(invalid.json()["field"], "destination")
        malformed = await self.client.put(
            "/api/line-web/settings/destination",
            headers=headers,
            content=b"[]",
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

    async def test_AC2_ADD4_dates_validation_has_no_upper_range_cap(self) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        same_day = await self.client.put(
            "/api/line-web/settings/dates",
            headers=headers,
            json={"date_start": TODAY.isoformat(), "date_end": TODAY.isoformat()},
        )
        self.assertEqual(same_day.status_code, 200)
        self.assertEqual(same_day.json()["date_start"], TODAY.isoformat())
        self.assertEqual(same_day.json()["date_end"], TODAY.isoformat())

        long_range = await self.client.put(
            "/api/line-web/settings/dates",
            headers=headers,
            json={"date_start": "2030-01-01", "date_end": "2030-02-15"},
        )
        self.assertEqual(long_range.status_code, 200)
        self.assertEqual(long_range.json()["date_start"], "2030-01-01")
        self.assertEqual(long_range.json()["date_end"], "2030-02-15")
        saved = self.store.get_user_search_settings("line:U-user")
        self.assertEqual(saved.date_start, date(2030, 1, 1))
        self.assertEqual(saved.date_end, date(2030, 2, 15))

        for body, field in (
            (
                {
                    "date_start": (TODAY - timedelta(days=1)).isoformat(),
                    "date_end": TODAY.isoformat(),
                },
                "date_start",
            ),
            (
                {"date_start": "2027-02-10", "date_end": "2027-02-09"},
                "date_start",
            ),
            ({"date_start": "2027-2-8", "date_end": "2027-02-09"}, "date_start"),
            (
                {"date_start": "2027-02-08", "date_end": "2027-02-30"},
                "date_end",
            ),
            ({"date_start": "2027-02-08"}, "date_end"),
            ({"date_start": 1, "date_end": "2027-02-09"}, "date_start"),
        ):
            with self.subTest(body=body):
                invalid = await self.client.put(
                    "/api/line-web/settings/dates",
                    headers=headers,
                    json=body,
                )
                self.assertEqual(invalid.status_code, 400)
                self.assertEqual(invalid.json()["error"], "invalid_request")
                self.assertEqual(invalid.json()["field"], field)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user").date_start,
            date(2030, 1, 1),
        )
        self.assertEqual(self.provider.plans, [])

    async def test_AC4_airlines_update_custom_add_reset_and_validation(self) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        response = await self.client.put(
            "/api/line-web/settings/airlines",
            headers=headers,
            json={"airlines": [" ci ", "br", "CI"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["airlines"], ["BR", "CI"])

        added = await self.client.put(
            "/api/line-web/settings/airlines",
            headers=headers,
            json={"airlines": ["BR", "CI", "zz"]},
        )
        self.assertEqual(added.status_code, 200)
        self.assertEqual(added.json()["airlines"], ["BR", "CI", "ZZ"])

        await self.client.put(
            "/api/line-web/settings/destination",
            headers=headers,
            json={"destination": "KIX"},
        )
        reset = await self.client.post(
            "/api/line-web/settings/airlines/reset", headers=headers
        )
        self.assertEqual(reset.status_code, 200)
        self.assertEqual(
            reset.json()["airlines"], sorted(self.settings.airlines)
        )
        self.assertEqual(reset.json()["destination"], "KIX")
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-user").airlines
        )

        for body in (
            {"airlines": []},
            {"airlines": ["C"]},
            {"airlines": ["CI", "!!"]},
            {"airlines": ["CI", 123]},
            {"airlines": "CI"},
            {},
        ):
            with self.subTest(body=body):
                invalid = await self.client.put(
                    "/api/line-web/settings/airlines",
                    headers=headers,
                    json=body,
                )
                self.assertEqual(invalid.status_code, 400)
                self.assertEqual(invalid.json()["error"], "invalid_request")
                self.assertEqual(invalid.json()["field"], "airlines")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user").airlines, None
        )
        self.assertEqual(self.provider.plans, [])

    async def test_AC5_notify_rules_disable_preserves_push_state_and_validation(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        later = await self.client.put(
            "/api/line-web/notify",
            headers=headers,
            json={"enabled": True, "time": "10:30"},
        )
        self.assertEqual(later.status_code, 200)
        self.assertEqual(later.json()["notify"], {"enabled": True, "time": "10:30"})
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").start_date, TODAY
        )

        for time_value, expected_start in (
            ("09:00", TODAY + timedelta(days=1)),
            ("08:00", TODAY + timedelta(days=1)),
            ("23:59", TODAY),
        ):
            with self.subTest(time=time_value):
                response = await self.client.put(
                    "/api/line-web/notify",
                    headers=headers,
                    json={"enabled": True, "time": time_value},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.store.get_notify_setting(
                        "line:U-user"
                    ).start_date,
                    expected_start,
                )

        before_invalid = self.store.get_notify_setting("line:U-user")
        for body, field in (
            ({"enabled": True, "time": "9:00"}, "time"),
            ({"enabled": True, "time": "24:00"}, "time"),
            ({"enabled": True, "time": "23:60"}, "time"),
            ({"enabled": True, "time": "09:00:00"}, "time"),
            ({"enabled": True, "time": ""}, "time"),
            ({"enabled": True}, "time"),
            ({"enabled": True, "time": 900}, "time"),
            ({"enabled": "true", "time": "10:00"}, "enabled"),
            ({"time": "10:00"}, "enabled"),
        ):
            with self.subTest(body=body):
                invalid = await self.client.put(
                    "/api/line-web/notify", headers=headers, json=body
                )
                self.assertEqual(invalid.status_code, 400)
                self.assertEqual(invalid.json()["field"], field)
                self.assertEqual(
                    self.store.get_notify_setting("line:U-user"),
                    before_invalid,
                )

        self.store.record_daily_push_state(
            "line:U-user", TODAY, "claimed", NOW
        )
        disabled = await self.client.put(
            "/api/line-web/notify",
            headers=headers,
            json={"enabled": False},
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(
            disabled.json()["notify"], {"enabled": False, "time": None}
        )
        self.assertFalse(
            self.store.get_notify_setting("line:U-user").enabled
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-user", TODAY), "claimed"
        )
        self.assertEqual(self.provider.plans, [])

    async def test_AC6_reset_clears_personal_settings_and_only_today_state(
        self,
    ) -> None:
        token_a = await self.long_token("U-a")
        token_b = await self.long_token("U-b")
        headers_a = self.bearer(token_a)
        headers_b = self.bearer(token_b)
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2030, 1, 1),
                date_end=date(2030, 1, 10),
                airlines=("CI",),
            ),
            NOW,
        )
        self.store.save_notify_setting("line:U-a", "10:30", TODAY, NOW)
        self.store.record_daily_push_state("line:U-a", TODAY, "claimed", NOW)
        self.store.record_daily_push_state(
            "line:U-a", TODAY - timedelta(days=1), "claimed", NOW
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(destination="NRT"),
            NOW,
        )
        self.store.save_notify_setting("line:U-b", "11:00", TODAY, NOW)

        response = await self.client.post(
            "/api/line-web/reset", headers=headers_a
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["destination"], "FUK")
        self.assertEqual(data["date_start"], DEFAULT_START.isoformat())
        self.assertEqual(data["date_end"], DEFAULT_END.isoformat())
        self.assertEqual(data["airlines"], sorted(self.settings.airlines))
        self.assertEqual(data["notify"], {"enabled": False, "time": None})
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertFalse(self.store.get_notify_setting("line:U-a").enabled)
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", TODAY)
        )
        self.assertEqual(
            self.store.get_daily_push_state(
                "line:U-a", TODAY - timedelta(days=1)
            ),
            "claimed",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b").destination,
            "NRT",
        )
        self.assertTrue(
            self.store.get_notify_setting("line:U-b").enabled
        )
        self.assertEqual(
            (
                await self.client.get(
                    "/api/line-web/settings", headers=headers_b
                )
            ).json()["destination"],
            "NRT",
        )
        self.assertEqual(
            (
                await self.client.get(
                    "/api/line-web/settings", headers=headers_a
                )
            ).status_code,
            200,
        )
        self.assertEqual(self.provider.plans, [])


class LineWebQueryTests(LineWebApiTestBase):
    async def test_AC7_query_results_sorted_fields_cache_and_no_line_messages(self) -> None:
        offers = (
            make_offer(
                departure_date=DEFAULT_START,
                return_date=DEFAULT_END,
                airline="星宇航空",
                airline_code="JX",
                total_price_twd=16800,
            ),
            make_offer(
                departure_date=DEFAULT_START,
                return_date=DEFAULT_END,
                airline="中華航空",
                airline_code="CI",
                total_price_twd=15800,
            ),
        )
        self.provider.results = default_results(offers=offers)
        token = await self.long_token()
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "results")
        self.assertEqual(len(data["offers"]), 2)
        self.assertEqual(
            [offer["total_price_twd"] for offer in data["offers"]],
            [15800, 16800],
        )
        first = data["offers"][0]
        for field in (
            "origin",
            "destination",
            "departure_date",
            "return_date",
            "airline",
            "airline_code",
            "departure_time",
            "arrival_time",
            "duration_minutes",
            "total_price_twd",
            "booking_url",
            "source",
            "queried_at",
        ):
            self.assertIn(field, first)
        self.assertEqual(first["airline_code"], "CI")
        self.assertNotIn("error_message", data)
        self.assertNotIn("message", data)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(TODAY), 1)
        self.assertEqual(self.line.replies, [])
        self.assertEqual(self.line.pushes, [])

        second = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), data)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(TODAY), 1)

        existing = await self.client.get(
            "/explore-flights-price",
            headers=self.bearer(QUERY_TOKEN),
        )
        self.assertEqual(existing.status_code, 200)
        self.assertEqual(existing.json(), data)
        self.assertEqual(len(self.provider.plans), 1)

    async def test_AC7_no_results_message_is_web_copy(self) -> None:
        self.provider.results = (
            make_date_result(
                DEFAULT_START, return_date=DEFAULT_END, offers=()
            ),
        )
        token = await self.long_token()
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "no_results")
        self.assertEqual(data["offers"], [])
        self.assertEqual(data["message"], "查無符合條件的機票。")
        self.assertEqual(len(self.provider.plans), 1)

    async def test_AC7_unconfigured_and_error_outcomes_hide_error_detail(self) -> None:
        self.provider.configured = False
        token = await self.long_token()
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "unconfigured")
        self.assertEqual(data["message"], SOURCE_UNCONFIGURED_MESSAGE)
        self.assertEqual(self.provider.plans, [])

        self.provider.configured = True
        self.provider.error = RuntimeError("INTERNAL-SECRET-DETAIL")
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["message"], GLOBAL_ERROR_MESSAGE)
        self.assertNotIn("error_message", data)
        self.assertNotIn("INTERNAL-SECRET-DETAIL", response.text)
        self.assertEqual(len(self.provider.plans), 1)

    async def test_AC7_validation_failure_does_not_call_provider_or_claim_quota(self) -> None:
        token = await self.long_token()
        with unittest.mock.patch.object(
            self.app.state.service,
            "effective_criteria",
            side_effect=SearchValidationError("bad", field="date_start"),
        ):
            response = await self.client.post(
                "/api/line-web/query", headers=self.bearer(token)
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["field"], "date_start")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

    async def test_AC7_rate_limited_and_quota_exhausted_share_existing_limits(self) -> None:
        for setting_name, mutate, expected_status, expected_message in (
            (
                "rate_limit",
                lambda settings: settings,
                "rate_limited",
                RATE_LIMITED_MESSAGE,
            ),
            (
                "daily_limit",
                lambda settings: settings,
                "quota_exhausted",
                QUOTA_EXHAUSTED_MESSAGE,
            ),
        ):
            with self.subTest(setting=setting_name):
                with tempfile.TemporaryDirectory() as td:
                    if setting_name == "rate_limit":
                        settings = make_settings(
                            Path(td),
                            rate_limit_max_queries=1,
                            rate_limit_window_minutes=60,
                            daily_search_limit=10,
                            query_token=QUERY_TOKEN,
                        )
                    else:
                        settings = make_settings(
                            Path(td),
                            rate_limit_max_queries=10,
                            rate_limit_window_minutes=60,
                            daily_search_limit=1,
                            query_token=QUERY_TOKEN,
                        )
                    store = NotificationStore(Path(td) / "state.sqlite3")
                    provider = FakeFlightProvider(default_results())
                    line = FakeLineClient()
                    app = create_app(
                        settings,
                        provider=provider,
                        transport=line,
                        store=store,
                        start_scheduler=False,
                        clock=lambda: self.current,
                    )
                    try:
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://test",
                        ) as client:
                            short = app.state.service.web_auth.issue_short_token(
                                "line:U-user", now=self.current
                            )
                            exchanged = await client.post(
                                "/api/line-web/token/exchange",
                                json={"token": short},
                            )
                            token = exchanged.json()["token"]
                            headers = {"Authorization": f"Bearer {token}"}
                            first = await client.post(
                                "/api/line-web/query", headers=headers
                            )
                            self.assertEqual(first.status_code, 200)
                            self.assertEqual(first.json()["status"], "results")
                            updated = await client.put(
                                "/api/line-web/settings/dates",
                                headers=headers,
                                json={
                                    "date_start": "2027-02-08",
                                    "date_end": "2027-02-13",
                                },
                            )
                            self.assertEqual(updated.status_code, 200)
                            second = await client.post(
                                "/api/line-web/query", headers=headers
                            )
                            self.assertEqual(second.status_code, 200)
                            self.assertEqual(
                                second.json()["status"], expected_status
                            )
                            self.assertEqual(
                                second.json()["message"], expected_message
                            )
                            self.assertEqual(second.json()["offers"], [])
                            self.assertEqual(len(provider.plans), 1)
                            self.assertEqual(store.search_count(TODAY), 1)
                    finally:
                        store.close()


class LineWebStaticPageTests(LineWebApiTestBase):
    async def test_AC1_AC12_static_page_and_assets_set_security_headers(
        self,
    ) -> None:
        response = await self.client.get("/line/settings")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        html = response.text
        for marker in (
            'id="bootStatus"',
            'id="destinationInput"',
            'id="startDate"',
            'id="endDate"',
            'id="airlineList"',
            'id="notifyEnabled"',
            'id="notifyTime"',
            'id="queryButton"',
            'id="resetSettingsButton"',
            "<style>",
            "<script>",
            "TravelBotLogic",
            "ngrok-skip-browser-warning",
            "正在載入設定，請稍候…",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("U-user", html)
        self.assertNotIn("/line/settings/assets/", html)
        self.assertIn("sha256-", response.headers["content-security-policy"])

        for asset, content_type in (
            ("settings.css", "text/css"),
            ("logic.js", "text/javascript"),
            ("settings.js", "text/javascript"),
        ):
            with self.subTest(asset=asset):
                asset_response = await self.client.get(
                    f"/line/settings/assets/{asset}"
                )
                self.assertEqual(asset_response.status_code, 200)
                self.assertIn(content_type, asset_response.headers["content-type"])
                self.assertIn(
                    "default-src 'self'",
                    asset_response.headers["content-security-policy"],
                )
                self.assertEqual(asset_response.headers["cache-control"], "no-store")

        missing = await self.client.get("/line/settings/assets/nope.js")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"error": "not_found"})


class LineWebWebhookTests(LineWebApiTestBase):
    def _signed_payload(self, events: list[dict]) -> tuple[bytes, dict[str, str]]:
        body = json.dumps({"events": events}, ensure_ascii=False).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                self.settings.line_channel_secret.encode(),
                body,
                hashlib.sha256,
            ).digest()
        ).decode()
        return body, {
            "x-line-signature": signature,
            "content-type": "application/json",
        }

    async def test_AC9_removed_commands_help_and_query_through_webhook(self) -> None:
        body, headers = self._signed_payload(
            [
                {
                    "type": "message",
                    "webhookEventId": "evt-follow",
                    "replyToken": "rt-follow",
                    "source": {"type": "user", "userId": "U-new"},
                    "message": {"id": "m-follow", "type": "text", "text": "/help"},
                },
                {
                    "type": "message",
                    "webhookEventId": "evt-old",
                    "replyToken": "rt-old",
                    "source": {"type": "user", "userId": "U-unregistered"},
                    "message": {"id": "m-old", "type": "text", "text": "/destination KIX"},
                },
                {
                    "type": "postback",
                    "webhookEventId": "evt-postback",
                    "replyToken": "rt-postback",
                    "source": {"type": "user", "userId": "U-postback"},
                    "postback": {
                        "data": "line_settings:dates_start",
                        "params": {"date": "2027-02-08"},
                    },
                },
                {
                    "type": "message",
                    "webhookEventId": "evt-query",
                    "replyToken": "rt-query",
                    "source": {"type": "user", "userId": "U-query"},
                    "message": {"id": "m-query", "type": "text", "text": "/query"},
                },
            ]
        )
        response = await self.client.post("/webhook", content=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        await self._wait_for(
            lambda: {"rt-follow", "rt-query"}
            <= {key for key, _ in self.line.reply_requests}
            and bool(self.line.push_requests)
        )

        # /help replies a Flex link with a real exchangeable short token
        help_replies = [
            messages
            for key, messages in self.line.reply_requests
            if key == "rt-follow"
        ]
        self.assertEqual(len(help_replies), 1)
        help_message = help_replies[0][0]
        self.assertIsInstance(help_message, StatusMessage)
        self.assertTrue(help_message.line_help_uri.startswith(
            "https://line-settings.example.test/line/settings#token="
        ))
        short_token = help_message.line_help_uri.split("#token=", 1)[1]
        exchange = await self.client.post(
            "/api/line-web/token/exchange", json={"token": short_token}
        )
        self.assertEqual(exchange.status_code, 200)
        self.assertIn("token", exchange.json())

        # Removed command / old postback: silent, no registry entry
        self.assertNotIn(
            "rt-old", [key for key, _ in self.line.reply_requests]
        )
        self.assertNotIn(
            "rt-postback", [key for key, _ in self.line.reply_requests]
        )
        registered = self.store.list_recipients()
        self.assertIn(("line", "U-new"), registered)
        self.assertNotIn(("line", "U-unregistered"), registered)
        self.assertNotIn(("line", "U-postback"), registered)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-unregistered"),
            UserSearchSettings(),
        )

        # /query was accepted and went through the existing ACK + push path
        query_replies = [
            messages[0]
            for key, messages in self.line.reply_requests
            if key == "rt-query"
        ]
        self.assertEqual(len(query_replies), 1)
        self.assertEqual(
            query_replies[0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertIsInstance(
            self.line.push_requests[0][1][0], CarouselMessage
        )

    async def test_AC9_follow_welcome_uses_line_copy(self) -> None:
        body, headers = self._signed_payload(
            [
                {
                    "type": "follow",
                    "webhookEventId": "evt-welcome",
                    "replyToken": "rt-welcome",
                    "source": {"type": "user", "userId": "U-follow"},
                }
            ]
        )
        response = await self.client.post("/webhook", content=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        await self._wait_for(lambda: bool(self.line.replies))
        self.assertEqual(len(self.line.replies), 1)
        message = self.line.replies[0][1]
        self.assertIsInstance(message, StatusMessage)
        self.assertEqual(
            message.text,
            LINE_WELCOME_MESSAGE_TEMPLATE.format(
                origin=self.settings.origin,
                destination=self.settings.destination,
            ),
        )
        self.assertNotIn("/destination", message.text)
        self.assertNotIn("/dates", message.text)
        self.assertIn("/help", message.text)
        rendered = self.line.rendered_reply_requests[0][0]
        self.assertEqual(
            rendered["quickReply"]["items"],
            [
                {
                    "type": "action",
                    "action": {
                        "type": "message",
                        "label": "立即查詢",
                        "text": "/query",
                    },
                },
                {
                    "type": "action",
                    "action": {
                        "type": "uri",
                        "label": "設定",
                        "uri": rendered["quickReply"]["items"][1]["action"]["uri"],
                    },
                },
            ],
        )
        self.assertTrue(
            rendered["quickReply"]["items"][1]["action"]["uri"].startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )


if __name__ == "__main__":
    unittest.main()
