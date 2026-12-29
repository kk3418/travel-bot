"""Real-socket behavior checks for settings display and transfer fallback.

Starts a real uvicorn server over a temporary SQLite file with the real
FastAPI app, service, store and web auth. Only the external LINE transport
and flight provider are fakes, so no real messages are sent and Google
Flights is never called.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx
import uvicorn

from scripts.live_behavior_check import validate_query_live_attempts
from tests.helpers import (
    NOW,
    FakeLineClient,
    FakeTelegramClient,
    launch_uvicorn,
    make_date_result,
    make_offer,
    make_settings,
    sign_line_webhook,
)
from travelbot.api import create_app
from travelbot.bot.base import (
    LINE_CHANNEL,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.store import NotificationStore


TODAY = NOW.date()
QUERY_TOKEN = "behavior-query-token-0123456789abcdef"
QUERY_PATH = "/explore-flights-price"


class ScenarioProvider:
    """Deterministic fake external flight provider for real service tests."""

    configured = True

    def __init__(
        self,
        *,
        direct_prices: tuple[int, ...] = (),
        fallback_prices: tuple[int, ...] = (),
        prices_by_max_stops: dict[int | None, tuple[int, ...]] | None = None,
        stops_by_max_stops: dict[int | None, int] | None = None,
    ) -> None:
        self.direct_prices = direct_prices
        self.fallback_prices = fallback_prices
        self.prices_by_max_stops = dict(prices_by_max_stops or {})
        self.stops_by_max_stops = dict(stops_by_max_stops or {})
        self.calls: list[tuple[int | None, str]] = []
        self.criteria: list[object] = []

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.calls.append((max_stops, criteria.destination))
        self.criteria.append(criteria)
        if max_stops in self.prices_by_max_stops:
            prices = self.prices_by_max_stops[max_stops]
        else:
            prices = (
                self.fallback_prices if max_stops == 1 else self.direct_prices
            )
        stops = self.stops_by_max_stops.get(
            max_stops, 1 if max_stops == 1 else 0
        )
        if not prices:
            return (
                make_date_result(
                    criteria.date_start,
                    return_date=criteria.date_end,
                    status="no_results",
                ),
            )
        return (
            make_date_result(
                criteria.date_start,
                return_date=criteria.date_end,
                offers=tuple(
                    make_offer(
                        origin=criteria.origin,
                        destination=criteria.destination,
                        departure_date=criteria.date_start,
                        return_date=criteria.date_end,
                        total_price_twd=price,
                        stops=stops,
                        booking_url=(
                            "https://www.google.com/travel/flights/search"
                            f"?tfs=smoke-{max_stops}-{index}"
                        ),
                    )
                    for index, price in enumerate(prices)
                ),
            ),
        )


class SettingsTransferBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.servers: list[tuple[httpx.AsyncClient, uvicorn.Server, asyncio.Task]] = []

    async def asyncTearDown(self) -> None:
        while self.servers:
            client, server, task = self.servers.pop()
            await client.aclose()
            server.should_exit = True
            await task
        self.temp_dir.cleanup()

    async def _launch(
        self,
        *,
        provider: ScenarioProvider,
        daily_search_limit: int = 10,
        rate_limit_max_queries: int = 10,
        rate_limit_window_minutes: int = 60,
        line: FakeLineClient | None = None,
        telegram: FakeTelegramClient | None = None,
        root: Path | None = None,
    ):
        base = root or self.root
        settings = make_settings(
            base,
            daily_search_limit=daily_search_limit,
            rate_limit_max_queries=rate_limit_max_queries,
            rate_limit_window_minutes=rate_limit_window_minutes,
            query_token=QUERY_TOKEN,
        )
        line_client = line or FakeLineClient()
        telegram_client = telegram or FakeTelegramClient()
        store = NotificationStore(settings.state_path)
        router = TransportRouter(
            {
                LINE_CHANNEL: line_client,
                TELEGRAM_CHANNEL: telegram_client,
            }
        )
        app = create_app(
            settings,
            provider=provider,  # type: ignore[arg-type]
            transport=router,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await launch_uvicorn(app)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
        self.servers.append((client, server, task))
        return app, client

    async def _long_token(self, app, client, user_key: str = "line:U-a") -> str:
        short = app.state.web_auth.issue_short_token(user_key, now=NOW)
        response = await client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["token"]

    def _signed_line_event(
        self,
        *,
        event_id: str,
        user_id: str,
        text: str = "",
    ) -> tuple[bytes, dict[str, str]]:
        event = {
            "type": "message",
            "webhookEventId": event_id,
            "replyToken": f"{event_id}-reply",
            "source": {"type": "user", "userId": user_id},
            "message": {"id": event_id, "type": "text", "text": text},
        }
        body = json.dumps({"events": [event]}, ensure_ascii=False).encode(
            "utf-8"
        )
        return body, sign_line_webhook(body, "test-channel-secret")

    async def test_AC1_AC2_settings_catalogs_display_and_sqlite_restart(
        self,
    ) -> None:
        provider = ScenarioProvider(direct_prices=(16780,))
        app, client = await self._launch(provider=provider)

        page = await client.get("/line/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="airlineDropdownButton"', page.text)
        self.assertIn('id="airlinePanel"', page.text)
        self.assertIn('id="limitAirlinesCheckbox"', page.text)
        self.assertIn('id="airlineFilterSection" hidden', page.text)
        self.assertIn("僅限特定航空", page.text)
        self.assertIn('id="destinationClearButton"', page.text)
        self.assertIn('aria-label="清除目的地"', page.text)
        self.assertIn(
            'placeholder="輸入代碼、國家、中文或英文搜尋"', page.text
        )
        self.assertIn("country", page.text)
        self.assertNotIn("autofocus", page.text)

        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        settings = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(settings.status_code, 200)
        payload = settings.json()
        self.assertIsNone(payload["airlines"])
        airports = {entry["code"]: entry for entry in payload["airports"]}
        self.assertEqual(len(airports), 142)
        self.assertTrue(all(entry["country"].strip() for entry in airports.values()))
        self.assertEqual(airports["FUK"]["country"], "日本")
        self.assertEqual(airports["HKG"]["country"], "香港")
        self.assertEqual(airports["MFM"]["country"], "澳門")
        airlines = {
            entry["code"]: entry for entry in payload["airlines_catalog"]
        }
        self.assertEqual(len(airlines), 129)
        self.assertEqual(airlines["DL"]["zh"], "達美航空")
        self.assertEqual(airlines["DE"]["zh"], "神鷹航空")
        self.assertEqual(airlines["LS"]["zh"], None)
        self.assertEqual(airlines["LS"]["en"], "Jet2.com")
        self.assertNotIn("QF", airlines)

        applied = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": "kix",
                "date_start": "2027-02-08",
                "date_end": "2027-02-14",
                "airlines": ["ci", "br"],
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["destination"], "KIX")
        self.assertEqual(
            airports["KIX"]["country"], "日本"
        )

        # Stop the process-level app and reopen the same SQLite state.
        old_client, server, task = self.servers.pop()
        await old_client.aclose()
        server.should_exit = True
        await task

        app2, client2 = await self._launch(provider=provider)
        settings2 = await client2.get(
            "/api/line-web/settings", headers=auth
        )
        self.assertEqual(settings2.status_code, 200)
        self.assertEqual(settings2.json()["destination"], "KIX")
        self.assertEqual(settings2.json()["airlines"], ["BR", "CI"])
        self.assertTrue(
            all(
                entry["country"].strip()
                for entry in settings2.json()["airports"]
            )
        )

    async def test_AC1_AC2_AC3_clear_button_markers_and_removed_code_compat(
        self,
    ) -> None:
        provider = ScenarioProvider(direct_prices=(16780,))
        app, client = await self._launch(provider=provider)

        page = await client.get("/line/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="destinationClearButton"', page.text)
        self.assertIn('aria-label="清除目的地"', page.text)
        self.assertNotIn("autofocus", page.text)

        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        settings = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(settings.status_code, 200)
        airports = {
            entry["code"]: entry for entry in settings.json()["airports"]
        }
        self.assertEqual(len(airports), 142)
        self.assertEqual(airports["FRA"]["country"], "德國")
        self.assertEqual(airports["CDG"]["country"], "法國")
        self.assertEqual(airports["LHR"]["country"], "英國")
        self.assertEqual(airports["SYD"]["country"], "澳洲")
        self.assertEqual(airports["JFK"]["country"], "美國")
        self.assertNotIn("KUL", airports)
        self.assertNotIn("TPE", airports)
        self.assertNotIn("ITM", airports)

        applied = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": "kul",
                "date_start": "2027-02-08",
                "date_end": "2027-02-14",
                "airlines": ["ci"],
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["destination"], "KUL")
        reloaded = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(reloaded.status_code, 200)
        self.assertEqual(reloaded.json()["destination"], "KUL")

    async def test_AC3_AC5_AC6_AC9_settings_max_stops_query_cache_and_tag(
        self,
    ) -> None:
        provider = ScenarioProvider(
            prices_by_max_stops={1: (15980, 16980), None: (14000,)},
            stops_by_max_stops={1: 1, None: 0},
        )
        app, client = await self._launch(provider=provider)
        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        current = (
            await client.get("/api/line-web/settings", headers=auth)
        ).json()
        self.assertIsNone(current["max_stops"])

        applied = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": current["destination"],
                "date_start": current["date_start"],
                "date_end": current["date_end"],
                "airlines": None,
                "max_stops": 1,
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["max_stops"], 1)

        first = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertEqual(body["status"], "results")
        self.assertEqual([offer["stops"] for offer in body["offers"]], [1, 1])
        self.assertEqual(
            [offer["total_price_twd"] for offer in body["offers"]],
            [15980, 16980],
        )
        self.assertEqual(provider.calls, [(1, "FUK")])
        self.assertEqual(app.state.store.search_count(TODAY), 1)
        self.assertEqual(app.state.store.recent_search_count(NOW, 60), 1)

        second = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), body)
        self.assertEqual(provider.calls, [(1, "FUK")])
        self.assertEqual(app.state.store.search_count(TODAY), 1)

        # The HTTP API omits max_stops => unrestricted, with a separate cache.
        api = await client.get(
            QUERY_PATH,
            headers={"Authorization": f"Bearer {QUERY_TOKEN}"},
        )
        self.assertEqual(api.status_code, 200)
        self.assertEqual(api.json()["offers"][0]["stops"], 0)
        self.assertEqual(api.json()["offers"][0]["total_price_twd"], 14000)
        self.assertEqual(provider.calls, [(1, "FUK"), (None, "FUK")])
        self.assertEqual(app.state.store.search_count(TODAY), 2)

    async def test_AC6_line_result_push_has_transfer_tag_real_webhook(
        self,
    ) -> None:
        provider = ScenarioProvider(
            prices_by_max_stops={1: (15980,)},
            stops_by_max_stops={1: 1},
        )
        line = FakeLineClient()
        app, client = await self._launch(provider=provider, line=line)
        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        current = (
            await client.get("/api/line-web/settings", headers=auth)
        ).json()
        applied = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": current["destination"],
                "date_start": current["date_start"],
                "date_end": current["date_end"],
                "airlines": None,
                "max_stops": 1,
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)

        body, headers = self._signed_line_event(
            event_id="result-transfer", user_id="U-a", text="/result"
        )
        line.reply_event.clear()
        line.push_event.clear()
        response = await client.post("/webhook", content=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        await asyncio.wait_for(line.push_event.wait(), timeout=2)

        self.assertEqual(
            line.reply_requests[0][1][0].text,
            "查詢中，完成後會再傳送結果。",
        )
        rendered_push = json.dumps(
            line.rendered_push_requests[-1], ensure_ascii=False
        )
        self.assertIn("轉機 1 次", rendered_push)
        self.assertEqual(provider.calls, [(1, "FUK")])
        self.assertEqual(app.state.store.search_count(TODAY), 1)

    async def test_AC1_AC5_quota_and_rate_limit_real_http(
        self,
    ) -> None:
        provider = ScenarioProvider(direct_prices=(15980,))
        app, client = await self._launch(
            provider=provider, daily_search_limit=1
        )
        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        first = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["status"], "results")
        self.assertEqual(provider.calls, [(None, "FUK")])
        self.assertEqual(app.state.store.search_count(TODAY), 1)

        # A distinct max_stops query is a cache miss; the shared daily quota
        # is exhausted and no second provider call is made.
        quota = await client.get(
            f"{QUERY_PATH}?max_stops=0",
            headers={"Authorization": f"Bearer {QUERY_TOKEN}"},
        )
        self.assertEqual(quota.status_code, 200)
        self.assertEqual(quota.json()["status"], "quota_exhausted")
        self.assertEqual(quota.json()["offers"], [])
        self.assertEqual(provider.calls, [(None, "FUK")])
        self.assertEqual(app.state.store.search_count(TODAY), 1)

        provider2 = ScenarioProvider(direct_prices=(15980,))
        rate_root = self.root / "rate-limit"
        rate_root.mkdir()
        app2, client2 = await self._launch(
            provider=provider2,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
            root=rate_root,
        )
        token2 = await self._long_token(app2, client2)
        response = await client2.post(
            "/api/line-web/query",
            headers={"Authorization": f"Bearer {token2}"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        self.assertEqual(provider2.calls, [(None, "FUK")])
        rate_limited = await client2.get(
            f"{QUERY_PATH}?max_stops=0",
            headers={"Authorization": f"Bearer {QUERY_TOKEN}"},
        )
        self.assertEqual(rate_limited.status_code, 429)
        self.assertEqual(rate_limited.json()["error"], "rate_limited")
        self.assertEqual(provider2.calls, [(None, "FUK")])
        self.assertEqual(app2.state.store.search_count(TODAY), 1)
        self.assertEqual(
            app2.state.store.recent_search_count(NOW, 60), 1
        )

    async def test_AC4_AC6_unrestricted_default_clear_restriction_and_query_criteria(
        self,
    ) -> None:
        provider = ScenarioProvider(direct_prices=(16780,))
        app, client = await self._launch(provider=provider)
        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        settings = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(settings.status_code, 200)
        self.assertIsNone(settings.json()["airlines"])

        first = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["status"], "results")
        self.assertEqual(len(provider.criteria), 1)
        self.assertEqual(provider.criteria[0].airlines, ())

        restricted = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": "FUK",
                "date_start": "2026-12-15",
                "date_end": "2026-12-22",
                "airlines": ["ci", "br"],
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(restricted.status_code, 200, restricted.text)
        self.assertEqual(restricted.json()["airlines"], ["BR", "CI"])
        second = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "results")
        self.assertEqual(len(provider.criteria), 2)
        self.assertEqual(provider.criteria[1].airlines, ("BR", "CI"))

        cleared = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": "FUK",
                "date_start": "2026-12-15",
                "date_end": "2026-12-22",
                "airlines": None,
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["airlines"])
        self.assertIsNone(
            app.state.store.get_user_search_settings("line:U-a").airlines
        )
        # The unrestricted cache entry from the first query is reused.
        third = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(third.status_code, 200)
        self.assertEqual(third.json(), first.json())
        self.assertEqual(len(provider.criteria), 2)

        old_client, server, task = self.servers.pop()
        await old_client.aclose()
        server.should_exit = True
        await task
        provider2 = ScenarioProvider(direct_prices=(16780,))
        _app2, client2 = await self._launch(provider=provider2)
        reloaded = await client2.get(
            "/api/line-web/settings", headers=auth
        )
        self.assertEqual(reloaded.status_code, 200)
        self.assertIsNone(reloaded.json()["airlines"])


    async def test_AC5_max_stops_persists_restart_and_rejects_invalid(
        self,
    ) -> None:
        provider = ScenarioProvider(
            prices_by_max_stops={1: (15980,)},
            stops_by_max_stops={1: 1},
        )
        app, client = await self._launch(provider=provider)
        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        current = (
            await client.get("/api/line-web/settings", headers=auth)
        ).json()
        body = {
            "destination": current["destination"],
            "date_start": current["date_start"],
            "date_end": current["date_end"],
            "airlines": None,
            "max_stops": 1,
            "notify": {"enabled": False},
        }
        applied = await client.put(
            "/api/line-web/settings", headers=auth, json=body
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["max_stops"], 1)
        invalid = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={**body, "destination": "NRT", "max_stops": 3},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()["field"], "max_stops")
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").destination,
            current["destination"],
        )

        old_client, server, task = self.servers.pop()
        await old_client.aclose()
        server.should_exit = True
        await task
        provider2 = ScenarioProvider(
            prices_by_max_stops={1: (15980,)},
            stops_by_max_stops={1: 1},
        )
        app2, client2 = await self._launch(provider=provider2)
        reloaded = await client2.get(
            "/api/line-web/settings", headers=auth
        )
        self.assertEqual(reloaded.status_code, 200)
        self.assertEqual(reloaded.json()["max_stops"], 1)
        query = await client2.post("/api/line-web/query", headers=auth)
        self.assertEqual(query.status_code, 200)
        self.assertEqual(query.json()["status"], "results")
        self.assertEqual(query.json()["offers"][0]["stops"], 1)
        self.assertEqual(provider2.calls, [(1, "FUK")])


    async def test_AC5_AC6_AC7_result_limit_default_legacy_validation_and_restart(
        self,
    ) -> None:
        provider = ScenarioProvider(direct_prices=(15980,))
        app, client = await self._launch(provider=provider)
        token = await self._long_token(app, client)
        auth = {"Authorization": f"Bearer {token}"}
        current = (
            await client.get("/api/line-web/settings", headers=auth)
        ).json()
        self.assertEqual(current["result_limit"], 5)
        self.assertEqual(current["notify"]["enabled"], False)
        body = {
            "destination": current["destination"],
            "date_start": current["date_start"],
            "date_end": current["date_end"],
            "airlines": None,
            "notify": {"enabled": False},
        }
        applied = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={**body, "result_limit": 25},
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["result_limit"], 25)
        self.assertNotIn("result_limit", applied.json()["notify"])
        invalid = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={**body, "result_limit": 7},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()["field"], "result_limit")
        self.assertEqual(
            app.state.store.get_notify_setting("line:U-a").result_limit, 25
        )
        legacy = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                **body,
                "notify": {"enabled": False, "result_limit": 20},
            },
        )
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["result_limit"], 20)
        old_client = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={**body, "notify": {"enabled": False}},
        )
        self.assertEqual(old_client.status_code, 200)
        self.assertEqual(old_client.json()["result_limit"], 5)
        await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={**body, "result_limit": 25},
        )

        old_client_conn, server, task = self.servers.pop()
        await old_client_conn.aclose()
        server.should_exit = True
        await task
        provider2 = ScenarioProvider(direct_prices=(15980,))
        _app2, client2 = await self._launch(provider=provider2)
        reloaded = await client2.get(
            "/api/line-web/settings", headers=auth
        )
        self.assertEqual(reloaded.status_code, 200)
        self.assertEqual(reloaded.json()["result_limit"], 25)


class LiveSmokeAssertionTests(unittest.TestCase):
    def test_accepts_single_attempt_unrestricted_sequences(self) -> None:
        validate_query_live_attempts(
            status="results", first_calls=1, max_stops_calls=[None]
        )
        validate_query_live_attempts(
            status="no_results",
            first_calls=1,
            max_stops_calls=[None, None],
        )
        validate_query_live_attempts(
            status="error", first_calls=1, max_stops_calls=[None, None]
        )
        validate_query_live_attempts(
            status="quota_exhausted", first_calls=0, max_stops_calls=[]
        )

    def test_rejects_fallback_or_non_default_attempt_sequences(self) -> None:
        with self.assertRaises(AssertionError):
            validate_query_live_attempts(
                status="results", first_calls=2, max_stops_calls=[0, 1]
            )
        with self.assertRaises(AssertionError):
            validate_query_live_attempts(
                status="results", first_calls=1, max_stops_calls=[0]
            )
        with self.assertRaises(AssertionError):
            validate_query_live_attempts(
                status="no_results",
                first_calls=2,
                max_stops_calls=[0, 1, 0, 1],
            )
        with self.assertRaises(AssertionError):
            validate_query_live_attempts(
                status="error", first_calls=1, max_stops_calls=[0, 0]
            )


if __name__ == "__main__":
    unittest.main()
