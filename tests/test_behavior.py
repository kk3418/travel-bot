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
from travelbot.config import Destination, Monitor, Settings
from travelbot.service import SOURCE_UNCONFIGURED_MESSAGE, TravelBotService
from travelbot.store import NotificationStore
from travelbot.tigerair import (
    DAILY_PRICES_SOURCE,
    HttpDailyPriceTransport,
    TigerairDailyPriceProvider,
)

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
DEPARTURE_DATE = date(2027, 1, 10)
RETURN_DATE = date(2027, 1, 15)


def behavior_monitor(monitor_id: str, destination_id: str) -> Monitor:
    return Monitor(
        id=monitor_id,
        enabled=True,
        destination=destination_id,
        max_price_twd=12000,
        trip_days=5,
        date_start=DEPARTURE_DATE,
        date_end=DEPARTURE_DATE,
    )


def behavior_settings(
    root: Path,
    *,
    destinations: dict[str, Destination],
    monitors: tuple[Monitor, ...],
    origins: tuple[str, ...] = ("TPE",),
) -> Settings:
    settings = make_settings(root, monitors=monitors)
    return replace(
        settings,
        origin_airports=origins,
        destinations=destinations,
        monitors=monitors,
        search_window_days=1,
    )


def single_route_settings(root: Path) -> Settings:
    return behavior_settings(
        root,
        destinations={
            "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
        },
        monitors=(behavior_monitor("osaka-5-days", "osaka"),),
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
                            "text": "立即查詢 5",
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
        self.store.record_notified("behavior-health-write", 1234, self.now)
        self.assertEqual(
            self.store.lowest_notified_price("behavior-health-write"), 1234
        )
        self.assertTrue(settings.state_path.is_file())
        self.assertEqual(self.upstream.calls, [])

    async def test_ac4_ac5_webhook_immediate_query_returns_daily_price_message(
        self,
    ) -> None:
        await self.start_real_server(single_route_settings(self.root))

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        message = texts[0]
        self.assertIsNotNone(message.flex)
        content = message_text_content(message)
        self.assertNotIn(SOURCE_UNCONFIGURED_MESSAGE, content)
        self.assertIn("TPE ⇄ KIX｜台灣虎航", content)
        self.assertIn("去程 2027-01-10｜3,000.00 TWD", content)
        self.assertIn("回程 2027-01-15｜4,000.00 TWD", content)
        self.assertIn("每日價格參考合計 NT$7,000", content)
        self.assertIn("每日價格指標，未確認含稅與可售總價", content)
        self.assertIn(f"來源：{DAILY_PRICES_SOURCE}", content)
        self.assertIn(f"查詢：{NOW.isoformat()}", content)
        self.assertNotIn("查無符合條件的機票", content)
        self.assertIn("日本低價機票提醒：1 筆，最低 NT$7,000", message.text)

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
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [("TPE", "KIX"), ("KIX", "TPE")],
        )

    async def test_ac3_ac6_non_japan_destinations_and_tsa_origins_are_not_queried_or_messaged(self) -> None:
        settings = behavior_settings(
            self.root,
            destinations={
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
                "busan": Destination("busan", "釜山", "韓國", ("PUS",)),
            },
            monitors=(
                behavior_monitor("osaka-5-days", "osaka"),
                behavior_monitor("busan-5-days", "busan"),
            ),
            origins=("TPE", "TSA"),
        )
        await self.start_real_server(settings)

        texts = await self.send_immediate_query()
        combined = "\n".join(message_text_content(message) for message in texts)

        self.assertEqual(len(texts), 1)
        self.assertIn("TPE ⇄ KIX｜台灣虎航", combined)
        self.assertNotIn("尚無可用查價來源", combined)
        self.assertNotIn("TSA", combined)
        self.assertNotIn("PUS", combined)
        self.assertNotIn("釜山", combined)
        self.assertNotIn(SOURCE_UNCONFIGURED_MESSAGE, combined)
        self.assertNotIn("查無符合條件的機票", combined)
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [("TPE", "KIX"), ("KIX", "TPE")],
        )
        self.assertFalse(
            any(
                origin == "TSA" or destination == "TSA" or "PUS" in (origin, destination)
                for origin, destination, _, _ in self.upstream.calls
            )
        )

    async def test_ac7_add2_route_failure_preserves_push_and_sqlite_details(self) -> None:
        settings = behavior_settings(
            self.root,
            destinations={
                "japan": Destination("japan", "日本", "日本", ("NRT", "KIX")),
            },
            monitors=(behavior_monitor("japan-5-days", "japan"),),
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
        self.assertNotIn("查無符合條件的機票", pushed)
        details = self.store.schedule_route_statuses(self.now.date())
        nrt_details = [
            detail
            for detail in details
            if detail[:3] == ("japan-5-days", "TPE", "NRT")
        ]
        self.assertEqual(len(nrt_details), 1)
        self.assertEqual(nrt_details[0][3], "error")
        self.assertIn("503 Service Unavailable", nrt_details[0][4])
        self.assertIn(
            ("japan-5-days", "TPE", "KIX", "ok", ""),
            details,
        )
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [("TPE", "NRT"), ("TPE", "KIX"), ("KIX", "TPE")],
        )
        self.assertEqual(self.store.budget_usage(self.now.date()), (3, 0))

    async def test_ac5_add4_scheduled_dedup_lower_price_and_manual_history(self) -> None:
        await self.start_real_server(single_route_settings(self.root))
        first_day = self.now

        first = await self.service.run_daily_search(first_day)

        self.assertEqual(first.status, "notified")
        self.assertEqual(len(self.line.pushes), 1)
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(self.line.pushes[0][1]))

        self.now = first_day + timedelta(days=1)
        second = await self.service.run_daily_search(self.now)

        self.assertEqual(second.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 1)
        self.assertEqual(self.store.schedule_status(self.now.date()), "no_new_offers")

        immediate_texts = await self.send_immediate_query()

        self.assertEqual(len(immediate_texts), 1)
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(immediate_texts[0]))
        self.assertEqual(len(self.line.pushes), 1)

        self.upstream.amounts[("TPE", "KIX")] = 2500
        self.upstream.amounts[("KIX", "TPE")] = 3500
        self.now = first_day + timedelta(days=2)
        third = await self.service.run_daily_search(self.now)

        self.assertEqual(third.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)
        self.assertIn("每日價格參考合計 NT$6,000", message_text_content(self.line.pushes[1][1]))
        self.assertEqual(self.store.schedule_status(self.now.date()), "notified")

    async def test_ac1_ac2_lowest_price_per_location_from_fallback_monitors(self) -> None:
        """Tokyo NRT/HND compare into one lowest message; Osaka queried via fallback monitor."""
        settings = behavior_settings(
            self.root,
            destinations={
                "tokyo": Destination("tokyo", "東京", "日本", ("NRT", "HND")),
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
            },
            monitors=(),
        )
        await self.start_real_server(settings)
        self.upstream.amounts[("TPE", "HND")] = 2000
        self.upstream.amounts[("HND", "TPE")] = 2500

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 1)
        message = texts[0]
        self.assertIsNotNone(message.flex)
        pages = message.flex["contents"]
        self.assertEqual(len(pages), 2)
        tokyo_page, osaka_page = str(pages[0]), str(pages[1])
        self.assertIn("TPE ⇄ HND", tokyo_page)
        self.assertIn("去程 2026-12-12｜2,000.00 TWD", tokyo_page)
        self.assertIn("回程 2026-12-17｜2,500.00 TWD", tokyo_page)
        self.assertIn("每日價格參考合計 NT$4,500", tokyo_page)
        self.assertIn("TPE ⇄ KIX", osaka_page)
        self.assertIn("每日價格參考合計 NT$7,000", osaka_page)
        self.assertNotIn("TPE ⇄ NRT", tokyo_page + osaka_page)
        self.assertNotIn("查無符合條件的機票", tokyo_page + osaka_page)
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [
                ("TPE", "NRT"),
                ("NRT", "TPE"),
                ("TPE", "HND"),
                ("HND", "TPE"),
                ("TPE", "KIX"),
                ("KIX", "TPE"),
            ],
        )
        self.assertEqual(self.store.budget_usage(self.now.date()), (6, 1))

    async def test_ac5_location_without_prices_reports_no_results_per_location(self) -> None:
        settings = behavior_settings(
            self.root,
            destinations={
                "tokyo": Destination("tokyo", "東京", "日本", ("NRT", "HND")),
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
            },
            monitors=(),
        )
        await self.start_real_server(settings)
        self.upstream.empty_routes.update({("TPE", "KIX"), ("KIX", "TPE")})

        texts = await self.send_immediate_query()

        self.assertEqual(len(texts), 2)
        self.assertIn("TPE ⇄ NRT", message_text_content(texts[0]))
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(texts[0]))
        self.assertEqual(texts[1].text, "大阪：查無符合條件的機票。")
        self.assertNotIn("尚無可用查價來源", "\n".join(message_text_content(m) for m in texts))
        self.assertEqual(
            [call[:2] for call in self.upstream.calls],
            [
                ("TPE", "NRT"),
                ("NRT", "TPE"),
                ("TPE", "HND"),
                ("HND", "TPE"),
                ("TPE", "KIX"),
                ("KIX", "TPE"),
            ],
        )

    async def test_ac8_add3_fourth_manual_query_and_restart_stop_before_io(self) -> None:
        await self.start_real_server(single_route_settings(self.root))

        first = await self.send_immediate_query()
        second = await self.send_immediate_query()

        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(first[0]))
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(second[0]))
        self.assertEqual(len(self.upstream.calls), 4)
        self.assertEqual(self.store.budget_usage(self.now.date()), (4, 2))

        original_provider = self.provider
        original_upstream = self.upstream
        await original_provider.close()
        restarted_upstream = IsolatedTigerairUpstream(self)
        restarted_provider = TigerairDailyPriceProvider(
            self.store, restarted_upstream.transport
        )
        self.replacement_providers.append(restarted_provider)
        self.app.state.provider = restarted_provider
        self.service.provider = restarted_provider

        third = await self.send_immediate_query()
        self.assertIn("每日價格參考合計 NT$7,000", message_text_content(third[0]))
        self.assertEqual(len(restarted_upstream.calls), 2)
        calls_before_fourth = len(restarted_upstream.calls)

        fourth = await self.send_immediate_query()

        self.assertEqual(len(fourth), 1)
        self.assertIn("TPE ⇄ KIX：查價額度已用盡", fourth[0].text)
        self.assertNotIn("查無符合條件的機票", fourth[0].text)
        self.assertNotIn("每日價格參考合計", fourth[0].text)
        self.assertEqual(len(restarted_upstream.calls), calls_before_fourth)
        self.assertEqual(len(original_upstream.calls), 4)
        self.assertEqual(self.store.budget_usage(self.now.date()), (6, 3))


if __name__ == "__main__":
    unittest.main()
