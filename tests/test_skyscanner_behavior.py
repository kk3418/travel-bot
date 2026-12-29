"""Real-socket behavior checks for the Skyscanner source and source settings.

Runs a real uvicorn server over a temporary SQLite file with the real FastAPI
app, service, store, web auth, RoutingFlightProvider and Skyscanner provider/
transport/parser. Only external HTTP boundaries (Skyscanner HTTP and LINE/
Telegram clients) are faked so tests are deterministic and send no messages.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import httpx

from tests.helpers import (
    search_event_count,
    NOW,
    FakeLineClient,
    FakeTelegramClient,
    launch_uvicorn,
    make_date_result,
    make_offer,
    make_settings,
)
from travelbot.api import create_app
from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL, TransportRouter
from travelbot.models import UserSearchSettings
from travelbot.provider import RoutingFlightProvider
from travelbot.skyscanner_provider import SkyscannerProvider
from travelbot.skyscanner_transport import SkyscannerHttpTransport
from travelbot.store import NotificationStore

FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "skyscanner_search.json").read_text(
        encoding="utf-8"
    )
)
QUERY_TOKEN = "behavior-token-0123456789abcdef"
DEPARTURE = date(2026, 12, 30)
RETURN = date(2027, 1, 6)


def make_search_html() -> str:
    config = {
        "cabinClass": "Economy",
        "adults": 1,
        "children": 0,
        "tripType": "return",
        "outboundDate": DEPARTURE.isoformat(),
        "inboundDate": RETURN.isoformat(),
        "origin": {"entityId": "128667054", "id": "TPE"},
        "destination": {"entityId": "128667957", "id": "FUK"},
    }
    return (
        '<html><script>window.__internal = {"flightSearch": '
        + json.dumps(config)
        + ', "viewId": "behavior-view-id"};</script></html>'
    )


class FakeResponse:
    def __init__(self, status_code=200, payload=None, *, text=None, url=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)
        self.url = url

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSkyscannerClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.cookies = type(
            "Cookies",
            (),
            {"clear": lambda self: None},
        )()
        self.closed = False
        self._polls = 0

    def get(self, url, **kwargs):
        self.calls.append(("GET", url))
        if "/transport/flights/" in url:
            return FakeResponse(text=make_search_html(), url=url)
        self._polls += 1
        if self._polls == 1:
            return FakeResponse(payload={"context": {"status": "incomplete"}})
        return FakeResponse(payload=FIXTURE)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url))
        return FakeResponse(
            payload={"context": {"status": "incomplete", "sessionId": "S1"}}
        )

    def close(self):
        self.closed = True


class RecordingProvider:
    def __init__(self, label: str) -> None:
        self.label = label
        self.configured = True
        self.plans = []

    async def search(self, criteria, *, now, max_stops=None):
        self.plans.append(criteria)
        return (
            make_date_result(
                criteria.date_start,
                return_date=criteria.date_end,
                offers=(
                    make_offer(
                        departure_date=criteria.date_start,
                        return_date=criteria.date_end,
                        source=self.label,
                    ),
                ),
            ),
        )


class SkyscannerBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = make_settings(self.root, query_token=QUERY_TOKEN)
        self.store = NotificationStore(self.settings.state_path)
        self.line = FakeLineClient()
        self.telegram = FakeTelegramClient()
        self.google = RecordingProvider("Google Flights")
        self.skyscanner_client = FakeSkyscannerClient()
        self.scanner_transport = SkyscannerHttpTransport(
            http_client=self.skyscanner_client,
            poll_interval_seconds=0.0,
        )
        self.scanner = SkyscannerProvider(
            transport=self.scanner_transport,
            max_attempts=1,
            retry_delay_seconds=0.0,
        )
        self.router = RoutingFlightProvider(
            {"google": self.google, "skyscanner": self.scanner}
        )
        self.app = create_app(
            self.settings,
            provider=self.router,
            transport=TransportRouter(
                {
                    LINE_CHANNEL: self.line,
                    TELEGRAM_CHANNEL: self.telegram,
                }
            ),
            store=self.store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        self.server, self.task, self.port = await launch_uvicorn(self.app)
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.port}", timeout=20.0
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.server.should_exit = True
        await self.task
        self.store.close()
        self.temp_dir.cleanup()

    async def long_token(self, user_key: str = "line:U-a") -> str:
        short = self.app.state.web_auth.issue_short_token(user_key, now=NOW)
        response = await self.client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["token"]

    @staticmethod
    def settings_body(**overrides):
        data = {
            "destination": "FUK",
            "date_start": DEPARTURE.isoformat(),
            "date_end": RETURN.isoformat(),
            "airlines": None,
            "max_stops": None,
            "source": "skyscanner",
            "notify": {"enabled": False},
        }
        data.update(overrides)
        return data

    async def test_AC5_AC6_AC7_real_service_source_selection_roundtrip_and_routing(self) -> None:
        token_a = await self.long_token("line:U-a")
        headers_a = {"Authorization": f"Bearer {token_a}"}
        initial = await self.client.get("/api/line-web/settings", headers=headers_a)
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json()["source"], "skyscanner")

        selected = await self.client.put(
            "/api/line-web/settings",
            headers=headers_a,
            json=self.settings_body(),
        )
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()["source"], "skyscanner")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").source,
            "skyscanner",
        )

        query_a = await self.client.post("/api/line-web/query", headers=headers_a)
        self.assertEqual(query_a.status_code, 200, query_a.text)
        payload_a = query_a.json()
        self.assertEqual(payload_a["status"], "results")
        self.assertEqual(len(payload_a["offers"]), 5)
        self.assertTrue(
            all(offer["source"] == "Skyscanner" for offer in payload_a["offers"])
        )
        self.assertTrue(
            all(
                offer["booking_url"].startswith(
                    "https://www.skyscanner.com.tw/transport/flights/tpe/fuk/"
                    "261230/270106/"
                )
                for offer in payload_a["offers"]
            )
        )
        self.assertEqual(self.google.plans, [])
        self.assertTrue(
            any(
                method == "POST" and "web-unified-search" in url
                for method, url in self.skyscanner_client.calls
            )
        )
        self.assertEqual(search_event_count(self.store), 1)

        # Cache hit: same selected source/date returns cached offers without
        # another provider/HTTP call.
        calls_before = len(self.skyscanner_client.calls)
        query_a_cached = await self.client.post(
            "/api/line-web/query", headers=headers_a
        )
        self.assertEqual(query_a_cached.status_code, 200)
        self.assertEqual(query_a_cached.json(), payload_a)
        self.assertEqual(len(self.skyscanner_client.calls), calls_before)
        self.assertEqual(search_event_count(self.store), 1)

        # Legacy settings payload omitting source preserves Skyscanner.
        legacy = self.settings_body(destination="KIX")
        legacy.pop("source")
        legacy_response = await self.client.put(
            "/api/line-web/settings", headers=headers_a, json=legacy
        )
        self.assertEqual(legacy_response.status_code, 200, legacy_response.text)
        self.assertEqual(legacy_response.json()["source"], "skyscanner")
        self.assertEqual(legacy_response.json()["destination"], "KIX")

        # Invalid source rejects atomically and leaves the saved row intact.
        before = self.store.get_user_search_settings("line:U-a")
        invalid = await self.client.put(
            "/api/line-web/settings",
            headers=headers_a,
            json=self.settings_body(destination="FUK", source="kiwi"),
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()["field"], "source")
        self.assertEqual(self.store.get_user_search_settings("line:U-a"), before)

        # Second user explicitly selects Google Flights; explicit choices
        # remain Google while unset users/HTTP API default to Skyscanner.
        token_b = await self.long_token("line:U-b")
        headers_b = {"Authorization": f"Bearer {token_b}"}
        put_b = await self.client.put(
            "/api/line-web/settings",
            headers=headers_b,
            json=self.settings_body(destination="FUK", source="google"),
        )
        self.assertEqual(put_b.status_code, 200, put_b.text)
        self.assertEqual(put_b.json()["source"], "google")
        query_b = await self.client.post("/api/line-web/query", headers=headers_b)
        self.assertEqual(query_b.status_code, 200, query_b.text)
        self.assertEqual(query_b.json()["offers"][0]["source"], "Google Flights")
        self.assertEqual(len(self.google.plans), 1)
        self.assertEqual(self.google.plans[0].source, "google")
        self.assertEqual(search_event_count(self.store), 2)

        # HTTP API has no per-user setting and uses the system default
        # Skyscanner; it shares the same criteria cache (quota unchanged).
        api_response = await self.client.get(
            "/explore-flights-price",
            params={
                "destination": "FUK",
                "date_start": DEPARTURE.isoformat(),
                "date_end": RETURN.isoformat(),
            },
            headers={"Authorization": f"Bearer {QUERY_TOKEN}"},
        )
        self.assertEqual(api_response.status_code, 200, api_response.text)
        self.assertEqual(
            api_response.json()["offers"][0]["source"], "Skyscanner"
        )
        self.assertEqual(len(self.google.plans), 1)
        self.assertEqual(search_event_count(self.store), 2)

    async def test_AC6_legacy_v3_db_serves_and_migrates_source_over_real_http(self) -> None:
        # Reuse the temp database by writing a legacy-shaped current row and
        # reopening the store/app is covered by unit migration tests; here we
        # verify HTTP GET resolves NULL stored source (legacy row) to "skyscanner".
        self.store.save_user_search_settings(
            "line:U-legacy",
            UserSearchSettings(
                destination="FUK",
                date_start=DEPARTURE,
                date_end=RETURN,
                source=None,
            ),
            NOW,
        )
        token = await self.long_token("line:U-legacy")
        response = await self.client.get(
            "/api/line-web/settings",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "skyscanner")


if __name__ == "__main__":
    unittest.main()
