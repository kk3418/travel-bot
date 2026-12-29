from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import unittest.mock
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx

from tests.helpers import (
    NOW_LATER as NOW,
    FakeFlightProvider,
    FakeLineClient,
    make_date_result,
    make_offer,
    make_settings,
    seed_notify_setting,
    sign_line_webhook,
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
from travelbot.web_auth import hash_token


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
        return self.issue_short_token_for(f"line:{user_id}", now=now)

    def issue_short_token_for(
        self, user_key: str, *, now: datetime | None = None
    ) -> str:
        return self.app.state.service.web_auth.issue_short_token(
            user_key, now=now or self.current
        )

    async def long_token(
        self, user_id: str = "U-user", *, now: datetime | None = None
    ) -> str:
        return await self.long_token_for(f"line:{user_id}", now=now)

    async def long_token_for(
        self, user_key: str, *, now: datetime | None = None
    ) -> str:
        short = self.issue_short_token_for(user_key, now=now or self.current)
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

    async def test_AC2_long_token_expiry_7_days(self) -> None:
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

    async def test_AC3_existing_long_tokens_are_capped_on_read(self) -> None:
        created = NOW - timedelta(days=7, hours=1)
        self.store.create_web_long_token(
            hash_token("old-7d-token"),
            "line:U-old",
            created + timedelta(days=7),
            created,
        )
        old = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("old-7d-token"),
        )
        self.assertEqual(old.status_code, 401)
        self.assertEqual(old.json(), {"error": "unauthorized"})

        recent_created = NOW - timedelta(hours=2)
        self.store.create_web_long_token(
            hash_token("recent-7d-token"),
            "telegram:777",
            recent_created + timedelta(days=7),
            recent_created,
        )
        recent = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("recent-7d-token"),
        )
        self.assertEqual(recent.status_code, 200)
        cutoff = recent_created + timedelta(days=7)
        self.current = cutoff - timedelta(microseconds=1)
        before_cutoff = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("recent-7d-token"),
        )
        self.assertEqual(before_cutoff.status_code, 200)
        self.current = cutoff
        at_cutoff = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("recent-7d-token"),
        )
        self.assertEqual(at_cutoff.status_code, 401)

        early_expiry = NOW + timedelta(minutes=10)
        self.store.create_web_long_token(
            hash_token("early-expiry-token"),
            "line:U-early",
            early_expiry,
            NOW,
        )
        self.current = early_expiry - timedelta(microseconds=1)
        before_early = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("early-expiry-token"),
        )
        self.assertEqual(before_early.status_code, 200)
        self.current = early_expiry
        at_early = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("early-expiry-token"),
        )
        self.assertEqual(at_early.status_code, 401)

        # expires_at is still in the future, but created_at + 7 days has
        # already passed: only the read-time max_age cap rejects it.
        self.current = NOW
        self.store.create_web_long_token(
            hash_token("cap-only-token"),
            "line:U-cap",
            NOW + timedelta(days=3),
            NOW - timedelta(days=8),
        )
        capped = await self.client.get(
            "/api/line-web/settings",
            headers=self.bearer("cap-only-token"),
        )
        self.assertEqual(capped.status_code, 401)
        self.assertEqual(capped.json(), {"error": "unauthorized"})

        for raw_token, user_key in (
            ("bad-channel-token", "foo:1"),
            ("missing-user-token", "telegram:"),
            ("missing-separator-token", "telegram"),
        ):
            with self.subTest(user_key=user_key):
                self.store.create_web_long_token(
                    hash_token(raw_token),
                    user_key,
                    NOW + timedelta(days=7),
                    NOW,
                )
                rejected = await self.client.get(
                    "/api/line-web/settings",
                    headers=self.bearer(raw_token),
                )
                self.assertEqual(rejected.status_code, 401)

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
            "/api/line-web/settings",
            headers=self.bearer(token_a),
            json={
                "destination": "KIX",
                "date_start": DEFAULT_START.isoformat(),
                "date_end": DEFAULT_END.isoformat(),
                "airlines": None,
                "notify": {"enabled": False},
            },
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
            "/api/line-web/settings",
            headers=self.bearer(token_a),
            json={
                "destination": "NRT",
                "date_start": DEFAULT_START.isoformat(),
                "date_end": DEFAULT_END.isoformat(),
                "airlines": None,
                "notify": {"enabled": False},
            },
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
        self.assertIsNone(data["airlines"])
        self.assertIsNone(data["max_stops"])
        self.assertEqual(data["result_limit"], 5)
        self.assertEqual(data["notify"], {"enabled": False, "time": None})
        self.assertEqual(data["today"], TODAY.isoformat())
        self.assertEqual(
            data["date_bounds"],
            {"start_min": TODAY.isoformat()},
        )
        airports = {entry["code"]: entry for entry in data["airports"]}
        self.assertEqual(len(airports), 142)
        self.assertEqual(airports["FUK"]["zh"], "福岡機場")
        self.assertEqual(airports["FUK"]["country"], "日本")
        self.assertEqual(airports["HKG"]["country"], "香港")
        self.assertEqual(airports["MFM"]["country"], "澳門")
        self.assertEqual(airports["FRA"]["country"], "德國")
        self.assertEqual(airports["MUC"]["country"], "德國")
        self.assertEqual(airports["CDG"]["country"], "法國")
        self.assertEqual(airports["LHR"]["country"], "英國")
        self.assertEqual(airports["JFK"]["country"], "美國")
        self.assertNotIn("KUL", airports)
        self.assertNotIn("TPE", airports)
        self.assertNotIn("ITM", airports)
        self.assertTrue(
            all(entry["country"].strip() for entry in data["airports"])
        )
        self.assertEqual(airports["FCO"]["en"], "Leonardo da Vinci–Fiumicino Airport")
        airlines = {entry["code"]: entry for entry in data["airlines_catalog"]}
        self.assertEqual(len(airlines), 129)
        self.assertEqual(airlines["CI"]["zh"], "中華航空")
        self.assertIsNone(airlines["U2"]["zh"])
        self.assertEqual(airlines["U2"]["en"], "easyJet")
        self.assertEqual(airlines["DL"]["zh"], "達美航空")
        self.assertEqual(airlines["DE"]["zh"], "神鷹航空")
        self.assertEqual(airlines["EY"]["zh"], "阿提哈德航空")
        self.assertEqual(airlines["SU"]["zh"], "俄羅斯航空")
        self.assertIsNone(airlines["LS"]["zh"])
        self.assertEqual(airlines["LS"]["en"], "Jet2.com")
        self.assertNotIn("QF", airlines)
        self.assertNotIn("ET", airlines)

    async def test_AC2_removed_airport_codes_remain_usable_as_saved_destination(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        self.store.save_user_search_settings(
            "line:U-user",
            UserSearchSettings(
                destination="PKX",
                date_start=date(2028, 1, 1),
                date_end=date(2028, 1, 10),
                airlines=None,
            ),
            NOW,
        )
        response = await self.client.get(
            "/api/line-web/settings", headers=headers
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        codes = {entry["code"] for entry in data["airports"]}
        self.assertEqual(len(codes), 142)
        for removed in ("PKX", "USM", "YNY", "HUI"):
            self.assertNotIn(removed, codes)
        self.assertEqual(data["destination"], "PKX")

        applied = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                "destination": " pkx ",
                "date_start": "2028-01-01",
                "date_end": "2028-01-10",
                "airlines": None,
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["destination"], "PKX")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user").destination,
            "PKX",
        )

    async def test_AC1_existing_overrides_outside_dropdown_range_are_displayed(
        self,
    ) -> None:
        token = await self.long_token()
        self.store.save_user_search_settings(
            "line:U-user",
            UserSearchSettings(
                destination="KUL",
                date_start=date(2028, 1, 1),
                date_end=date(2028, 1, 10),
                airlines=("ZZ", "CI"),
            ),
            NOW,
        )
        seed_notify_setting(
            self.store, "line:U-user", "10:30", TODAY, NOW
        )
        response = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["destination"], "KUL")
        self.assertNotIn(
            "KUL", {entry["code"] for entry in data["airports"]}
        )
        self.assertEqual(data["date_start"], "2028-01-01")
        self.assertEqual(data["date_end"], "2028-01-10")
        self.assertEqual(data["airlines"], ["CI", "ZZ"])
        self.assertEqual(data["result_limit"], 5)
        self.assertEqual(
            data["notify"],
            {"enabled": True, "time": "10:30"},
        )

        applied = await self.client.put(
            "/api/line-web/settings",
            headers=self.bearer(token),
            json={
                "destination": "KUL",
                "date_start": "2028-01-01",
                "date_end": "2028-01-10",
                "airlines": ["CI", "ZZ"],
                "notify": {"enabled": True, "time": "10:30"},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["destination"], "KUL")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user").destination,
            "KUL",
        )

    async def test_AC7_put_settings_null_airlines_clears_restriction(self) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        restricted = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                "destination": "KIX",
                "date_start": "2030-01-01",
                "date_end": "2030-01-10",
                "airlines": ["BR", "CI"],
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(restricted.status_code, 200)
        self.assertEqual(restricted.json()["airlines"], ["BR", "CI"])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user").airlines,
            ("BR", "CI"),
        )

        cleared = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                "destination": "KIX",
                "date_start": "2030-01-01",
                "date_end": "2030-01-10",
                "airlines": None,
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["airlines"])
        saved = self.store.get_user_search_settings("line:U-user")
        self.assertEqual(saved.destination, "KIX")
        self.assertIsNone(saved.airlines)
        rows = self.store._connection.execute(
            "SELECT COUNT(*) FROM user_airline_settings WHERE user_id = ?",
            ("line:U-user",),
        ).fetchone()[0]
        self.assertEqual(rows, 0)

        # Omitting the airlines key is equivalent to null (unrestricted).
        self.store.save_user_search_settings(
            "line:U-user",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2030, 1, 1),
                date_end=date(2030, 1, 10),
                airlines=("JL",),
            ),
            NOW,
        )
        omitted = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                "destination": "KIX",
                "date_start": "2030-01-01",
                "date_end": "2030-01-10",
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(omitted.status_code, 200, omitted.text)
        self.assertIsNone(omitted.json()["airlines"])
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-user").airlines
        )

    async def test_AC7_put_settings_rejects_empty_or_non_list_airlines(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        base = {
            "destination": "KIX",
            "date_start": "2030-01-01",
            "date_end": "2030-01-10",
            "notify": {"enabled": False},
        }
        for value in ([], "", "CI", 123, True, ["CI", "!!"], [123], {"a": 1}):
            with self.subTest(value=value):
                response = await self.client.put(
                    "/api/line-web/settings",
                    headers=headers,
                    json={**base, "airlines": value},
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["field"], "airlines")
                self.assertIsNone(
                    self.store.get_user_search_settings("line:U-user").airlines
                )
        self.assertEqual(self.provider.plans, [])

    async def test_AC1_AC8_put_whole_settings_saves_every_field_atomically(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        body = {
            "destination": " kix ",
            "date_start": "2030-01-01",
            "date_end": "2030-03-01",
            "airlines": [" ci ", "br", "CI"],
            "notify": {"enabled": True, "time": "10:30"},
        }
        response = await self.client.put(
            "/api/line-web/settings", headers=headers, json=body
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["destination"], "KIX")
        self.assertEqual(data["date_start"], "2030-01-01")
        self.assertEqual(data["date_end"], "2030-03-01")
        self.assertEqual(data["airlines"], ["BR", "CI"])
        self.assertEqual(data["result_limit"], 5)
        self.assertEqual(data["notify"], {"enabled": True, "time": "10:30"})
        self.assertEqual(data["date_bounds"], {"start_min": TODAY.isoformat()})

        saved = self.store.get_user_search_settings("line:U-user")
        self.assertEqual(saved.destination, "KIX")
        self.assertEqual(saved.date_start, date(2030, 1, 1))
        self.assertEqual(saved.date_end, date(2030, 3, 1))
        self.assertEqual(saved.airlines, ("BR", "CI"))
        notify = self.store.get_notify_setting("line:U-user")
        self.assertTrue(notify.enabled)
        self.assertEqual(notify.daily_time, "10:30")
        self.assertEqual(notify.start_date, TODAY)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

        reloaded = await self.client.get(
            "/api/line-web/settings", headers=headers
        )
        self.assertEqual(reloaded.json(), data)

        early = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                **body,
                "notify": {"enabled": True, "time": "08:00"},
            },
        )
        self.assertEqual(early.status_code, 200)
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").start_date,
            TODAY + timedelta(days=1),
        )

    async def test_AC2_AC7_put_whole_settings_validation_is_all_or_nothing(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        baseline_body = {
            "destination": "KIX",
            "date_start": "2027-02-08",
            "date_end": "2027-02-15",
            "airlines": ["BR", "CI"],
            "notify": {"enabled": True, "time": "10:30"},
        }
        baseline = await self.client.put(
            "/api/line-web/settings", headers=headers, json=baseline_body
        )
        self.assertEqual(baseline.status_code, 200)
        baseline_data = baseline.json()
        baseline_settings = self.store.get_user_search_settings("line:U-user")
        baseline_notify = self.store.get_notify_setting("line:U-user")

        invalid_bodies = (
            ({**baseline_body, "destination": "XX"}, "destination"),
            ({**baseline_body, "destination": "TPE"}, "destination"),
            (
                {
                    **baseline_body,
                    "destination": "NRT",
                    "date_start": (TODAY - timedelta(days=1)).isoformat(),
                },
                "date_start",
            ),
            (
                {
                    **baseline_body,
                    "date_start": "2027-03-10",
                    "date_end": "2027-03-09",
                },
                "date_start",
            ),
            ({**baseline_body, "date_start": "2027-2-8"}, "date_start"),
            ({**baseline_body, "date_end": "2027-02-30"}, "date_end"),
            (
                {
                    "destination": "NRT",
                    "date_end": "2027-02-15",
                    "airlines": ["CI"],
                    "notify": {"enabled": False},
                },
                "date_start",
            ),
            ({**baseline_body, "airlines": []}, "airlines"),
            ({**baseline_body, "airlines": ["CI", "!!"]}, "airlines"),
            ({**baseline_body, "airlines": "CI"}, "airlines"),
            (
                {
                    "destination": "NRT",
                    "date_start": "2027-02-08",
                    "date_end": "2027-02-15",
                    "airlines": ["CI"],
                },
                "notify",
            ),
            (
                {
                    **baseline_body,
                    "notify": "bogus",
                },
                "notify",
            ),
            (
                {
                    **baseline_body,
                    "notify": {"enabled": True, "time": "9:00"},
                },
                "time",
            ),
            (
                {
                    **baseline_body,
                    "notify": {"enabled": True, "time": "24:00"},
                },
                "time",
            ),
            (
                {
                    **baseline_body,
                    "notify": {"enabled": True},
                },
                "time",
            ),
            (
                {
                    **baseline_body,
                    "notify": {"enabled": "true", "time": "10:00"},
                },
                "enabled",
            ),
        )
        with unittest.mock.patch.object(
            self.store,
            "save_web_settings_bundle",
            wraps=self.store.save_web_settings_bundle,
        ) as save_mock:
            for body, expected_field in invalid_bodies:
                with self.subTest(expected_field=expected_field, body=body):
                    response = await self.client.put(
                        "/api/line-web/settings", headers=headers, json=body
                    )
                    self.assertEqual(response.status_code, 400)
                    payload = response.json()
                    self.assertEqual(payload["error"], "invalid_request")
                    self.assertEqual(payload["field"], expected_field)
                    self.assertTrue(payload["message"])
                    self.assertEqual(
                        self.store.get_user_search_settings("line:U-user"),
                        baseline_settings,
                    )
                    self.assertEqual(
                        self.store.get_notify_setting("line:U-user"),
                        baseline_notify,
                    )
            self.assertEqual(save_mock.call_count, 0)

            malformed = await self.client.put(
                "/api/line-web/settings",
                headers=headers,
                content=b"[]",
            )
            self.assertEqual(malformed.status_code, 400)
            self.assertEqual(malformed.json(), {"error": "invalid_request"})
            self.assertEqual(save_mock.call_count, 0)

        self.assertEqual(
            (
                await self.client.get(
                    "/api/line-web/settings", headers=headers
                )
            ).json(),
            baseline_data,
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

    async def test_AC8_ADD2_put_disabled_notify_ignores_invalid_time_and_keeps_state(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        initial = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                "destination": "KIX",
                "date_start": "2027-02-08",
                "date_end": "2027-02-15",
                "airlines": ["CI"],
                "notify": {"enabled": True, "time": "10:30"},
            },
        )
        self.assertEqual(initial.status_code, 200)
        self.store.record_daily_push_state(
            "line:U-user", TODAY, "claimed", NOW
        )
        response = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                "destination": "NRT",
                "date_start": "2027-03-01",
                "date_end": "2027-03-05",
                "airlines": ["BR"],
                "notify": {"enabled": False, "time": "not-a-time"},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["destination"], "NRT")
        self.assertEqual(data["result_limit"], 5)
        self.assertEqual(data["notify"], {"enabled": False, "time": None})
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").enabled, False
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-user", TODAY), "claimed"
        )

    async def test_AC11_telegram_token_reads_writes_and_queries_own_settings(
        self,
    ) -> None:
        line_token = await self.long_token("U-a")
        telegram_token = await self.long_token_for("telegram:777")
        line_settings = await self.client.put(
            "/api/line-web/settings",
            headers=self.bearer(line_token),
            json={
                "destination": "NRT",
                "date_start": "2027-02-08",
                "date_end": "2027-02-12",
                "airlines": ["BR"],
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(line_settings.status_code, 200)
        telegram_settings = await self.client.put(
            "/api/line-web/settings",
            headers=self.bearer(telegram_token),
            json={
                "destination": "KIX",
                "date_start": "2027-03-01",
                "date_end": "2027-03-07",
                "airlines": ["CI", "JL"],
                "notify": {"enabled": True, "time": "10:30"},
            },
        )
        self.assertEqual(telegram_settings.status_code, 200)
        self.assertEqual(telegram_settings.json()["destination"], "KIX")
        self.assertEqual(
            self.store.get_user_search_settings("telegram:777").destination,
            "KIX",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination,
            "NRT",
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:777").daily_time,
            "10:30",
        )
        self.assertFalse(
            self.store.get_notify_setting("line:U-a").enabled
        )

        # Passing another user id in the query string is ignored.
        telegram_get = await self.client.get(
            "/api/line-web/settings?user_id=line:U-a",
            headers=self.bearer(telegram_token),
        )
        self.assertEqual(telegram_get.status_code, 200)
        self.assertEqual(telegram_get.json()["destination"], "KIX")
        line_get = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(line_token)
        )
        self.assertEqual(line_get.json()["destination"], "NRT")

        self.provider.results = (
            make_date_result(
                date(2027, 3, 1),
                return_date=date(2027, 3, 7),
                offers=(
                    make_offer(
                        departure_date=date(2027, 3, 1),
                        return_date=date(2027, 3, 7),
                    ),
                ),
            ),
        )
        telegram_query = await self.client.post(
            "/api/line-web/query", headers=self.bearer(telegram_token)
        )
        self.assertEqual(telegram_query.status_code, 200)
        self.assertEqual(telegram_query.json()["status"], "results")
        self.assertEqual(len(self.provider.plans), 1)
        plan = self.provider.plans[0]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.date_start, date(2027, 3, 1))
        self.assertEqual(plan.date_end, date(2027, 3, 7))
        self.assertEqual(plan.airlines, ("CI", "JL"))

        self.provider.results = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 12),
                offers=(
                    make_offer(
                        departure_date=date(2027, 2, 8),
                        return_date=date(2027, 2, 12),
                    ),
                ),
            ),
        )
        line_query = await self.client.post(
            "/api/line-web/query", headers=self.bearer(line_token)
        )
        self.assertEqual(line_query.status_code, 200)
        self.assertEqual(line_query.json()["status"], "results")
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.provider.plans[1].destination, "NRT")
        self.assertEqual(self.line.replies, [])
        self.assertEqual(self.line.pushes, [])

    async def test_AC3_get_settings_normalizes_expired_dates_without_writeback(
        self,
    ) -> None:
        token = await self.long_token()
        old_start = TODAY - timedelta(days=5)
        old_end = old_start + timedelta(days=7)
        self.store.save_user_search_settings(
            "line:U-user",
            UserSearchSettings(
                destination="KIX",
                date_start=old_start,
                date_end=old_end,
            ),
            NOW,
        )
        response = await self.client.get(
            "/api/line-web/settings", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        shifted_start = TODAY + timedelta(days=1)
        self.assertEqual(data["date_start"], shifted_start.isoformat())
        self.assertEqual(
            data["date_end"],
            (shifted_start + timedelta(days=7)).isoformat(),
        )
        stored = self.store.get_user_search_settings("line:U-user")
        self.assertEqual(stored.date_start, old_start)
        self.assertEqual(stored.date_end, old_end)
        self.assertEqual(stored.destination, "KIX")

    async def test_AC2_removed_per_field_endpoints_return_404(self) -> None:
        """The settings page only uses the bundle PUT; the six removed
        per-field/reset routes must no longer exist (Starlette's default 404,
        no custom handler)."""
        token = await self.long_token()
        headers = self.bearer(token)
        for method, path in (
            ("PUT", "/api/line-web/settings/destination"),
            ("PUT", "/api/line-web/settings/dates"),
            ("PUT", "/api/line-web/settings/airlines"),
            ("POST", "/api/line-web/settings/airlines/reset"),
            ("PUT", "/api/line-web/notify"),
            ("POST", "/api/line-web/reset"),
        ):
            with self.subTest(f"{method} {path}"):
                response = await self.client.request(
                    method, path, headers=headers, json={}
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), {"detail": "Not Found"})
        self.assertEqual(
            self.store.get_user_search_settings("line:U-user"),
            UserSearchSettings(),
        )
        self.assertFalse(self.store.get_notify_setting("line:U-user").enabled)


    async def test_AC5_AC6_put_and_get_max_stops_roundtrip_validation_and_query(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        body = {
            "destination": "KIX",
            "date_start": "2027-02-08",
            "date_end": "2027-02-15",
            "airlines": None,
            "notify": {"enabled": False},
        }
        for value in (0, 1, 2):
            response = await self.client.put(
                "/api/line-web/settings",
                headers=headers,
                json={**body, "max_stops": value},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["max_stops"], value)
            self.assertEqual(
                self.store.get_user_search_settings("line:U-user").max_stops,
                value,
            )
            reloaded = await self.client.get(
                "/api/line-web/settings", headers=headers
            )
            self.assertEqual(reloaded.json()["max_stops"], value)

        cleared = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={**body, "max_stops": None},
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertIsNone(cleared.json()["max_stops"])
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-user").max_stops
        )

        # Omitting the key (old settings JS) is the same as null.
        await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={**body, "max_stops": 1},
        )
        omitted = await self.client.put(
            "/api/line-web/settings", headers=headers, json=body
        )
        self.assertEqual(omitted.status_code, 200)
        self.assertIsNone(omitted.json()["max_stops"])
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-user").max_stops
        )

        baseline = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={**body, "max_stops": 2},
        )
        self.assertEqual(baseline.status_code, 200)
        for value in (3, -1, "0", "1", "2", True, False, 1.0, 0.5, [], {}):
            with self.subTest(value=value):
                response = await self.client.put(
                    "/api/line-web/settings",
                    headers=headers,
                    json={**body, "destination": "NRT", "max_stops": value},
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "invalid_request")
                self.assertEqual(response.json()["field"], "max_stops")
                saved = self.store.get_user_search_settings("line:U-user")
                self.assertEqual(saved.destination, "KIX")
                self.assertEqual(saved.max_stops, 2)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

        # Saved max_stops is applied to settings-page queries and persists
        # in the SQLite store for a fresh handle/restart.
        await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={**body, "max_stops": 1},
        )
        self.provider.results = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 15),
                offers=(
                    make_offer(
                        departure_date=date(2027, 2, 8),
                        return_date=date(2027, 2, 15),
                    ),
                ),
            ),
        )
        query = await self.client.post("/api/line-web/query", headers=headers)
        self.assertEqual(query.status_code, 200)
        self.assertEqual(query.json()["status"], "results")
        self.assertEqual(self.provider.plans[-1].max_stops, 1)
        self.assertEqual(self.provider.max_stops_calls, [1])
        reopened = NotificationStore(
            Path(self.temp_dir.name) / "state.sqlite3"
        )
        try:
            self.assertEqual(
                reopened.get_user_search_settings("line:U-user").max_stops, 1
            )
        finally:
            reopened.close()


    async def test_AC5_AC6_AC7_AC8_result_limit_top_level_legacy_and_validation(
        self,
    ) -> None:
        token = await self.long_token()
        headers = self.bearer(token)
        initial = await self.client.get(
            "/api/line-web/settings", headers=headers
        )
        self.assertEqual(initial.json()["result_limit"], 5)
        self.assertEqual(
            initial.json()["notify"],
            {"enabled": False, "time": None},
        )
        body = {
            "destination": "KIX",
            "date_start": "2027-02-08",
            "date_end": "2027-02-15",
            "airlines": None,
            "notify": {"enabled": False},
        }
        for value in (5, 10, 15, 20, 25):
            response = await self.client.put(
                "/api/line-web/settings",
                headers=headers,
                json={**body, "result_limit": value},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["result_limit"], value)
            self.assertNotIn("result_limit", response.json()["notify"])
            self.assertEqual(
                self.store.get_notify_setting("line:U-user").result_limit,
                value,
            )
            reloaded = await self.client.get(
                "/api/line-web/settings", headers=headers
            )
            self.assertEqual(reloaded.json()["result_limit"], value)
            self.assertEqual(
                reloaded.json()["notify"], {"enabled": False, "time": None}
            )

        # Enabling/disabling push preserves the top-level result limit.
        enabled = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                **body,
                "result_limit": 25,
                "notify": {"enabled": True, "time": "10:30"},
            },
        )
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(
            enabled.json()["notify"],
            {"enabled": True, "time": "10:30"},
        )
        self.assertEqual(enabled.json()["result_limit"], 25)
        disabled = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={**body, "result_limit": 25},
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(
            disabled.json()["notify"], {"enabled": False, "time": None}
        )
        self.assertEqual(disabled.json()["result_limit"], 25)

        # Legacy settings pages send notify.result_limit only.
        legacy = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                **body,
                "notify": {"enabled": False, "result_limit": 20},
            },
        )
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["result_limit"], 20)
        self.assertNotIn("result_limit", legacy.json()["notify"])
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").result_limit, 20
        )
        reloaded_legacy = await self.client.get(
            "/api/line-web/settings", headers=headers
        )
        self.assertEqual(reloaded_legacy.json()["result_limit"], 20)

        # Top-level key takes precedence over legacy notify.result_limit,
        # even when the legacy value is invalid.
        mixed = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                **body,
                "result_limit": 10,
                "notify": {"enabled": False, "result_limit": 25},
            },
        )
        self.assertEqual(mixed.status_code, 200, mixed.text)
        self.assertEqual(mixed.json()["result_limit"], 10)
        mixed_bad_legacy = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                **body,
                "result_limit": 15,
                "notify": {"enabled": False, "result_limit": "bad"},
            },
        )
        self.assertEqual(mixed_bad_legacy.status_code, 200, mixed_bad_legacy.text)
        self.assertEqual(mixed_bad_legacy.json()["result_limit"], 15)
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").result_limit, 15
        )

        # Old clients omitting both reset to the default 5.
        omitted = await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={**body, "notify": {"enabled": False}},
        )
        self.assertEqual(omitted.status_code, 200)
        self.assertEqual(omitted.json()["result_limit"], 5)
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").result_limit, 5
        )

        # Invalid values reject atomically for both top-level and legacy keys.
        await self.client.put(
            "/api/line-web/settings",
            headers=headers,
            json={
                **body,
                "result_limit": 25,
                "notify": {"enabled": True, "time": "10:30"},
            },
        )
        for value in (0, 1, 26, -5, "5", True, False, 5.0, 5.5, [], {}, None):
            with self.subTest(value=value):
                top_level = await self.client.put(
                    "/api/line-web/settings",
                    headers=headers,
                    json={
                        **body,
                        "destination": "NRT",
                        "result_limit": value,
                    },
                )
                self.assertEqual(top_level.status_code, 400)
                self.assertEqual(top_level.json()["error"], "invalid_request")
                self.assertEqual(top_level.json()["field"], "result_limit")
                legacy_invalid = await self.client.put(
                    "/api/line-web/settings",
                    headers=headers,
                    json={
                        **body,
                        "destination": "NRT",
                        "notify": {
                            "enabled": False,
                            "result_limit": value,
                        },
                    },
                )
                self.assertEqual(legacy_invalid.status_code, 400)
                self.assertEqual(legacy_invalid.json()["error"], "invalid_request")
                self.assertEqual(legacy_invalid.json()["field"], "result_limit")
                saved = self.store.get_user_search_settings("line:U-user")
                self.assertEqual(saved.destination, "KIX")
                notify = self.store.get_notify_setting("line:U-user")
                self.assertTrue(notify.enabled)
                self.assertEqual(notify.result_limit, 25)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(TODAY), 0)

        reopened = NotificationStore(
            Path(self.temp_dir.name) / "state.sqlite3"
        )
        try:
            self.assertEqual(
                reopened.get_notify_setting("line:U-user").result_limit, 25
            )
        finally:
            reopened.close()


class LineWebQueryTests(LineWebApiTestBase):
    async def test_AC4_line_web_query_includes_codeshare_tag(self) -> None:
        offer = make_offer(
            departure_date=DEFAULT_START,
            return_date=DEFAULT_END,
            airline="全日空航空",
            airline_code="NH",
            airline_tag="承攬：長榮航空",
        )
        self.provider.results = default_results(offers=(offer,))
        token = await self.long_token()
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        first = response.json()["offers"][0]
        self.assertEqual(first["airline"], "全日空航空")
        self.assertEqual(first["airline_code"], "NH")
        self.assertEqual(first["airline_tag"], "承攬：長榮航空")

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
                return_departure_time=time(14, 0),
                return_arrival_time=time(16, 0),
                return_duration_minutes=120,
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
            "airline_tag",
            "departure_time",
            "arrival_time",
            "duration_minutes",
            "return_departure_time",
            "return_arrival_time",
            "return_duration_minutes",
            "total_price_twd",
            "booking_url",
            "source",
            "queried_at",
        ):
            self.assertIn(field, first)
        self.assertEqual(first["return_departure_time"], "14:00:00")
        self.assertEqual(first["return_arrival_time"], "16:00:00")
        self.assertEqual(first["return_duration_minutes"], 120)
        self.assertEqual(first["airline_code"], "CI")
        self.assertEqual(first["airline_tag"], "")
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

    async def test_AC2_AC9_line_web_query_applies_personal_limit_and_http_api_stays_25(
        self,
    ) -> None:
        offers = tuple(
            make_offer(
                departure_date=DEFAULT_START,
                return_date=DEFAULT_END,
                total_price_twd=50000 - index,
            )
            for index in range(30)
        )
        self.provider.results = default_results(offers=offers)
        seed_notify_setting(
            self.store,
            "line:U-user",
            "09:00",
            TODAY,
            NOW,
            result_limit=5,
        )
        token = await self.long_token()
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "results")
        self.assertEqual(len(data["offers"]), 5)
        self.assertEqual(
            [offer["total_price_twd"] for offer in data["offers"]],
            list(range(49971, 49976)),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-user").result_limit, 5
        )

        # The shared cache stays complete and the HTTP API keeps 25 offers.
        existing = await self.client.get(
            "/explore-flights-price",
            headers=self.bearer(QUERY_TOKEN),
        )
        self.assertEqual(existing.status_code, 200)
        self.assertEqual(len(existing.json()["offers"]), 25)
        self.assertEqual(
            [offer["total_price_twd"] for offer in existing.json()["offers"]],
            list(range(49971, 49996)),
        )
        self.assertEqual(len(self.provider.plans), 1)

        # Raising the personal limit reuses the same complete cached outcome.
        settings = (
            await self.client.get(
                "/api/line-web/settings", headers=self.bearer(token)
            )
        ).json()
        updated = await self.client.put(
            "/api/line-web/settings",
            headers=self.bearer(token),
            json={
                "destination": settings["destination"],
                "date_start": settings["date_start"],
                "date_end": settings["date_end"],
                "airlines": settings["airlines"],
                "max_stops": settings["max_stops"],
                "source": settings["source"],
                "notify": {"enabled": False},
                "result_limit": 25,
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        again = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(len(again.json()["offers"]), 25)
        self.assertEqual(len(self.provider.plans), 1)

    async def test_AC2_result_limit_updated_during_web_search_uses_latest_value(
        self,
    ) -> None:
        offers = tuple(
            make_offer(
                departure_date=DEFAULT_START,
                return_date=DEFAULT_END,
                total_price_twd=50000 - index,
            )
            for index in range(30)
        )
        self.provider.results = default_results(offers=offers)
        seed_notify_setting(
            self.store,
            "line:U-user",
            "09:00",
            TODAY,
            NOW,
            result_limit=25,
        )
        original_search = self.provider.search

        async def search_and_update(*args, **kwargs):
            self.store._connection.execute(
                "UPDATE user_push_settings SET result_limit = 10 "
                "WHERE user_id = ?",
                ("line:U-user",),
            )
            return await original_search(*args, **kwargs)

        self.provider.search = search_and_update  # type: ignore[method-assign]
        token = await self.long_token()
        response = await self.client.post(
            "/api/line-web/query", headers=self.bearer(token)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["offers"]), 10)
        self.assertEqual(
            [offer["total_price_twd"] for offer in response.json()["offers"]],
            list(range(49971, 49981)),
        )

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
        self.assertEqual(self.provider.max_stops_calls, [None])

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
                                "/api/line-web/settings",
                                headers=headers,
                                json={
                                    "destination": "KIX",
                                    "date_start": "2027-02-08",
                                    "date_end": "2027-02-13",
                                    "airlines": None,
                                    "notify": {"enabled": False},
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
            'id="startDate" type="date"',
            'id="endDate" type="date"',
            'id="maxStops"',
            "轉機次數上限",
            '<option value="">不限航班</option>',
            '<option value="0">直飛</option>',
            '<option value="1">最多轉機 1 次</option>',
            '<option value="2">最多轉機 2 次</option>',
            'id="limitAirlinesCheckbox"',
            'id="airlineFilterSection" hidden',
            '僅限特定航空',
            'id="airlineList"',
            'id="airlineSearchInput"',
            'id="addAirlineInput"',
            'id="notifyEnabled"',
            'id="notifyTime"',
            'id="resultLimit"',
            "回傳筆數",
            '<option value="5">5 筆</option>',
            '<option value="10">10 筆</option>',
            '<option value="15">15 筆</option>',
            '<option value="20">20 筆</option>',
            '<option value="25">25 筆</option>',
            'id="queryButton"',
            'id="applySettingsButton"',
            'id="revertSettingsButton"',
            ">套用<",
            ">還原變更<",
            "<style>",
            "<script>",
            "TravelBotLogic",
            "ngrok-skip-browser-warning",
            "正在載入設定，請稍候…",
            "表單最下方「套用」",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("id=\"resetSettingsButton\"", html)
        self.assertNotIn("id=\"resetAirlinesButton\"", html)
        self.assertNotIn("id=\"destinationApply\"", html)
        self.assertNotIn("inputmode=\"numeric\"", html)
        self.assertNotIn("maxlength=\"2\"", html)
        self.assertNotIn("重設航空公司", html)
        self.assertNotIn("重設個人設定", html)
        self.assertNotIn("U-user", html)
        self.assertNotIn("/line/settings/assets/", html)
        self.assertIn("sha256-", response.headers["content-security-policy"])
        settings_js = (
            Path(__file__).resolve().parents[1]
            / "travelbot"
            / "web"
            / "settings.js"
        ).read_text(encoding="utf-8")
        self.assertNotIn("回到 LINE", settings_js)
        self.assertNotIn("請從 LINE", settings_js)
        self.assertIn("聊天室", settings_js)
        self.assertIn("toastError", settings_js)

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
        return body, sign_line_webhook(
            body, self.settings.line_channel_secret
        )

    async def test_AC9_removed_commands_help_and_result_through_webhook(self) -> None:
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
                    "webhookEventId": "evt-result",
                    "replyToken": "rt-result",
                    "source": {"type": "user", "userId": "U-result"},
                    "message": {"id": "m-result", "type": "text", "text": "/result"},
                },
            ]
        )
        response = await self.client.post("/webhook", content=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        await self._wait_for(
            lambda: {"rt-follow", "rt-result"}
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

        # /result was accepted and went through the existing ACK + push path
        result_replies = [
            messages[0]
            for key, messages in self.line.reply_requests
            if key == "rt-result"
        ]
        self.assertEqual(len(result_replies), 1)
        self.assertEqual(
            result_replies[0].text, QUERY_IN_PROGRESS_MESSAGE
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
                        "text": "/result",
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
