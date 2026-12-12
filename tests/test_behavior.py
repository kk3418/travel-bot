from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import uvicorn

from tests.helpers import FakeLineClient, make_settings, message_text_content
from travelbot.api import create_app
from travelbot.config import Destination, Settings
from travelbot.service import QUOTA_EXHAUSTED_MESSAGE, TravelBotService
from travelbot.store import NotificationStore
from travelbot.tigerair import (
    DAILY_PRICES_SOURCE,
    HttpDailyPriceTransport,
    TigerairDailyPriceProvider,
)


NOW = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
# The search window starts one month out: 2026-12-11 + 30 days.
WINDOW_START = date(2027, 1, 10)
RETURN_DATE = date(2027, 1, 15)


def behavior_settings(
    root: Path,
    *,
    destinations: dict[str, Destination],
    origins: tuple[str, ...] = ("TPE",),
    search_days: int = 1,
) -> Settings:
    settings = make_settings(root)
    return replace(
        settings,
        origin_airports=origins,
        destinations=destinations,
        search_days=search_days,
    )


def single_route_settings(root: Path) -> Settings:
    return behavior_settings(
        root,
        destinations={"osaka": Destination("osaka", "大阪", "日本", ("KIX",))},
    )


class IsolatedTigerairUpstream:
    """Real HTTP transport/parser with only the external upstream socket mocked."""

    def __init__(self, behavior: "TigerairBehaviorTests") -> None:
        self.behavior = behavior
        self.calls: list[tuple[str, str, date, date]] = []
        self.fail_routes: set[tuple[str, str]] = set()
        self.empty_routes: set[tuple[str, str]] = set()
        self.amounts: dict[tuple[str, str], int] = {}
        self.transport = HttpDailyPriceTransport(
            transport=httpx.MockTransport(self._handle),
            clock=lambda: self.behavior.now,
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        origin = params["origin"]
        destination = params["destination"]
        since = date.fromisoformat(params["since"])
        until = date.fromisoformat(params["until"])
        self.calls.append((origin, destination, since, until))
        if (origin, destination) in self.fail_routes:
            return httpx.Response(503, json={"error": "isolated upstream failure"})
        if (origin, destination) in self.empty_routes:
            return httpx.Response(200, json={"data": []})

        amount = self.amounts.get(
            (origin, destination), 3000 if origin == "TPE" else 4000
        )
        rows = []
        current = since
        while current <= until:
            rows.append(
                {
                    "origin": origin,
                    "destination": destination,
                    "date": current.isoformat(),
                    "currency": "TWD",
                    "amount": amount,
                }
            )
            current += timedelta(days=1)
        return httpx.Response(200, json={"data": rows})


class TigerairBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.now = NOW
        self.line = FakeLineClient()
        self.replacement_providers: list[TigerairDailyPriceProvider] = []
        self.webhook_event_number = 0
        self.client: httpx.AsyncClient | None = None
        self.server: uvicorn.Server | None = None
        self.server_task: asyncio.Task[None] | None = None
        self.server_socket: socket.socket | None = None

    async def asyncTearDown(self) -> None:
        if self.client is not None:
            await self.client.aclose()
        for provider in self.replacement_providers:
            await provider.close()
        if self.server is not None:
            self.server.should_exit = True
        if self.server_task is not None:
            await asyncio.wait_for(self.server_task, timeout=5)
        if self.server_socket is not None:
            self.server_socket.close()
        self.temp_dir.cleanup()

    async def start_real_server(self, settings: Settings) -> None:
        self.settings = settings
        self.store = NotificationStore(settings.state_path)
        self.upstream = IsolatedTigerairUpstream(self)
        # Patch only construction of the external HTTP transport. The app still
        # assembles its production provider, service, scheduler object, and store.
        with patch(
            "travelbot.api.HttpDailyPriceTransport",
            return_value=self.upstream.transport,
        ):
            self.app = create_app(
                settings,
                line_client=self.line,
                store=self.store,
                start_scheduler=False,
            )
        self.provider = self.app.state.provider
        self.service = self.app.state.service
        self.service._clock = lambda: self.now

        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.bind(("127.0.0.1", 0))
        self.server_socket.listen()
        port = self.server_socket.getsockname()[1]
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=port,
            lifespan="on",
            log_level="warning",
            access_log=False,
        )
        self.server = uvicorn.Server(config)
        self.server_task = asyncio.create_task(
            self.server.serve(sockets=[self.server_socket])
        )

        async def wait_until_started() -> None:
            while not self.server.started:
                if self.server_task.done():
                    await self.server_task
                    raise RuntimeError("Uvicorn stopped before startup completed.")
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_until_started(), timeout=5)
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            timeout=httpx.Timeout(5),
        )

    async def send_immediate_query(self) -> tuple[str, ...]:
        assert self.client is not None
        self.webhook_event_number += 1
        event_number = self.webhook_event_number
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": f"behavior-event-{event_number}",
                        "replyToken": f"behavior-reply-{event_number}",
                        "source": {"type": "user", "userId": "U-allowed"},
                        "message": {
                            "id": f"behavior-message-{event_number}",
                            "type": "text",
                            "text": "立即查詢",
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                self.settings.line_channel_secret.encode("utf-8"),
                body,
                hashlib.sha256,
            ).digest()
        ).decode("ascii")
        self.line.reply_event.clear()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers={
                "x-line-signature": signature,
                "content-type": "application/json",
            },
        )
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(self.line.reply_event.wait(), timeout=5)
        reply_token, texts = self.line.reply_requests[-1]
        self.assertEqual(reply_token, f"behavior-reply-{event_number}")
        return texts

    async def test_health_real_uvicorn_default_provider_and_temp_sqlite(self) -> None:
        settings = single_route_settings(self.root)
        await self.start_real_server(settings)
        assert self.client is not None

        response = await self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "ok",
                "flight_source": "configured",
                "line_webhook": "configured",
            },
        )
        self.assertIsInstance(self.provider, TigerairDailyPriceProvider)
        self.assertIsInstance(self.provider.transport, HttpDailyPriceTransport)
        self.assertIsInstance(self.service, TravelBotService)
        self.assertIs(self.app.state.store, self.store)
        self.assertNotEqual(Path(self.store.path), Path("data/travelbot.sqlite3"))
        # The redesigned schema carries the three surviving mechanisms.
        self.assertTrue(self.settings.state_path.is_file())
        self.assertTrue(self.store.claim_webhook_event("behavior-health", self.now))
        self.assertEqual(self.store.budget_usage(self.now.date()), (0, 0))
        self.upstream.calls.clear()

    async def test_immediate_query_returns_daily_price_message_over_real_stack(self) -> None:
        await self.start_real_server(single_route_settings(self.root))

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        message = texts[0]
        self.assertIsNotNone(message.flex)
        content = message_text_content(message)
        self.assertIn("TPE ⇄ KIX｜台灣虎航", content)
        self.assertIn("去程 2027-01-10｜3,000.00 TWD", content)
        self.assertIn("回程 2027-01-15｜4,000.00 TWD", content)
        self.assertIn("每日價格參考合計 NT$7,000", content)
        self.assertIn("每日價格指標，未確認含稅與可售總價", content)
        self.assertIn(f"來源：{DAILY_PRICES_SOURCE}", content)
        self.assertIn(f"查詢：{NOW.isoformat()}", content)
        self.assertEqual(message.text, "大阪低價機票提醒：1 筆，最低 NT$7,000")

        booking_url = message.flex["contents"][0]["footer"]["contents"][0]["action"]["uri"]
        parsed = urlparse(booking_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.hostname, "booking.tigerairtw.com")
        query = parse_qs(parsed.query)
        self.assertEqual(query["outbound"], ["TPE-KIX"])
        self.assertEqual(query["inbound"], ["KIX-TPE"])
        self.assertEqual(query["departureDate"], ["2027-01-10"])
        self.assertEqual(query["returnDate"], ["2027-01-15"])
        self.assertEqual(query["adult"], ["1"])
        self.assertEqual(query["type"], ["roundTrip"])

    async def test_search_window_starts_one_month_out_with_env_days(self) -> None:
        # The shared date range begins 30 days after today and spans exactly
        # the configured number of departure dates.
        settings = behavior_settings(
            self.root,
            destinations={"osaka": Destination("osaka", "大阪", "日本", ("KIX",))},
            search_days=3,
        )
        await self.start_real_server(settings)

        await self.send_immediate_query()

        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [("TPE", "KIX"), ("KIX", "TPE")],
        )
        outbound_since, outbound_until = self.upstream.calls[0][2:]
        self.assertEqual(outbound_since, WINDOW_START)
        self.assertEqual(outbound_until, WINDOW_START + timedelta(days=2))
        inbound_since, inbound_until = self.upstream.calls[1][2:]
        self.assertEqual(inbound_since, WINDOW_START + timedelta(days=5))
        self.assertEqual(inbound_until, WINDOW_START + timedelta(days=7))

    async def test_unsupported_destinations_and_origins_never_hit_the_upstream(self) -> None:
        # Every destination in the file is searched; Tigerair-covered routes
        # are fetched, uncovered ones come back unsupported without spending
        # request budget, and none of them produces a message or a status text.
        settings = behavior_settings(
            self.root,
            destinations={
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
                "busan": Destination("busan", "釜山", "韓國", ("PUS",)),
            },
            origins=("TPE", "TSA"),
        )
        await self.start_real_server(settings)

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        combined = message_text_content(texts[0])
        self.assertIn("TPE ⇄ KIX｜台灣虎航", combined)
        self.assertNotIn("TSA", combined)
        self.assertNotIn("PUS", combined)
        self.assertNotIn("釜山", combined)
        self.assertNotIn("查無符合條件", combined)
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [("TPE", "KIX"), ("KIX", "TPE")],
        )
        self.assertEqual(self.store.budget_usage(self.now.date()), (2, 1))

    async def test_route_failure_rides_the_destination_carousel(self) -> None:
        settings = behavior_settings(
            self.root,
            destinations={
                "japan": Destination("japan", "日本", "日本", ("NRT", "KIX")),
            },
        )
        await self.start_real_server(settings)
        self.upstream.fail_routes.add(("TPE", "NRT"))

        with self.assertLogs("travelbot.tigerair", level="WARNING"):
            result = await self.service.run_daily_search(self.now)

        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(result.matches, 1)
        self.assertEqual(len(self.line.pushes), 1)
        pushed = message_text_content(self.line.pushes[0][1])
        self.assertIn("TPE ⇄ KIX｜台灣虎航", pushed)
        self.assertIn("每日價格參考合計 NT$7,000", pushed)
        self.assertIn(
            "⚠️ 部分航線未能完成查價：TPE ⇄ NRT：來源錯誤，暫時無法完成查價。",
            pushed,
        )
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [("TPE", "NRT"), ("TPE", "KIX"), ("KIX", "TPE")],
        )
        self.assertEqual(self.store.budget_usage(self.now.date()), (3, 0))

    async def test_daily_push_repeats_unchanged_offers_day_after_day(self) -> None:
        # The dedup history is gone: an unchanged price reappears on every
        # day's push.
        await self.start_real_server(single_route_settings(self.root))

        first = await self.service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(self.line.pushes[0][1]))

        self.now = self.now + timedelta(days=1)
        second = await self.service.run_daily_search(self.now)
        self.assertEqual(second.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(self.line.pushes[1][1]))
        self.assertEqual(self.store.schedule_status(self.now.date()), "notified")

    async def test_immediate_query_resends_the_push_content_on_the_same_day(self) -> None:
        await self.start_real_server(single_route_settings(self.root))
        await self.service.run_daily_search(self.now)
        pushed_count = len(self.line.pushes)

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        self.assertIsNotNone(texts[0].flex)
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(texts[0]))
        self.assertEqual(len(self.line.pushes), pushed_count)

    async def test_empty_destination_stays_silent_in_the_immediate_reply(self) -> None:
        # Osaka returns no prices; the immediate query is push content only,
        # so there is no per-destination "no results" text — Tokyo's carousel
        # is the whole reply.
        settings = behavior_settings(
            self.root,
            destinations={
                "tokyo": Destination("tokyo", "東京", "日本", ("NRT",)),
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
            },
        )
        await self.start_real_server(settings)
        self.upstream.empty_routes.update({("TPE", "KIX"), ("KIX", "TPE")})

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        content = message_text_content(texts[0])
        self.assertIn("TPE ⇄ NRT", content)
        self.assertIn("東京低價機票提醒：1 筆", texts[0].text)
        self.assertNotIn("查無符合條件", content)
        self.assertNotIn("大阪", content)

    async def test_destination_with_twelve_combinations_shows_only_cheapest_eight(self) -> None:
        settings = behavior_settings(
            self.root,
            destinations={"osaka": Destination("osaka", "大阪", "日本", ("KIX",))},
            search_days=12,
        )
        await self.start_real_server(settings)

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        pages = texts[0].flex["contents"]
        self.assertEqual(len(pages), 8)
        content = message_text_content(texts[0])
        self.assertIn("去程 2027-01-10", content)
        self.assertIn("去程 2027-01-17", content)
        self.assertNotIn("去程 2027-01-18", content)
        self.assertNotIn("去程 2027-01-21", content)
        self.assertEqual(texts[0].text, "大阪低價機票提醒：8 筆，最低 NT$7,000")

    async def test_fourth_manual_query_hits_the_quota_wall_before_any_io(self) -> None:
        await self.start_real_server(single_route_settings(self.root))

        for _ in range(3):
            texts = await self.send_immediate_query()
            self.assertIn("每日價格參考合計 NT$7,000", message_text_content(texts[0]))

        calls_before_fourth = len(self.upstream.calls)
        fourth = await self.send_immediate_query()

        self.assertEqual(len(fourth), 1)
        self.assertEqual(fourth[0].text, QUOTA_EXHAUSTED_MESSAGE)
        self.assertNotIn("每日價格參考合計", fourth[0].text)
        self.assertEqual(len(self.upstream.calls), calls_before_fourth)
        self.assertEqual(self.store.budget_usage(self.now.date()), (6, 3))


if __name__ == "__main__":
    unittest.main()
