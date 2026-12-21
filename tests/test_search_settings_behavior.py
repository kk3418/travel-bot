from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import uvicorn

from tests.helpers import (
    FakeLineClient,
    FakeTelegramClient,
    expected_line_command_quick_reply_items,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
)
from travelbot.api import create_app
from travelbot.bot.base import (
    LINE_CHANNEL,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.bot.line import _message_objects
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.telegram import (
    HttpTelegramClient,
    message_payloads,
    normalize_update,
)
from travelbot.models import UserSearchSettings
from travelbot.service import (
    AIRLINES_ADD_PROMPT,
    AIRLINES_AT_LEAST_ONE_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    TravelBotService,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
DEFAULT_CONFIG_AIRLINES = ("BR", "CI", "CX", "IT", "JL", "JX")


class SearchSettingsProvider:
    configured = True

    def __init__(self, *, fail_predicate=None) -> None:
        self.fail_predicate = fail_predicate
        self.plans = []

    async def search(self, plan, *, now):
        self.plans.append(plan)
        if self.fail_predicate is not None and self.fail_predicate(plan):
            raise RuntimeError("blocked")
        code = plan.airlines[0]
        return (
            make_date_result(
                plan.date_start,
                return_date=plan.date_end,
                offers=(
                    make_offer(
                        origin=plan.origin,
                        destination=plan.destination,
                        departure_date=plan.date_start,
                        return_date=plan.date_end,
                        airline=code,
                        airline_code=code,
                    ),
                ),
            ),
        )


class BlockingProvider:
    configured = True

    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def search(self, plan, *, now):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        code = plan.airlines[0]
        return (
            make_date_result(
                plan.date_start,
                return_date=plan.date_end,
                offers=(
                    make_offer(
                        origin=plan.origin,
                        destination=plan.destination,
                        departure_date=plan.date_start,
                        return_date=plan.date_end,
                        airline=code,
                        airline_code=code,
                    ),
                ),
            ),
        )


class GatedReplyLine(FakeLineClient):
    def __init__(self) -> None:
        super().__init__()
        self.reply_started = asyncio.Event()
        self.release_reply = asyncio.Event()

    async def reply(self, reply_token: str, text: str) -> None:
        self.reply_started.set()
        await self.release_reply.wait()
        await super().reply(reply_token, text)


async def _start_server(app):
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not server.started:
        if loop.time() > deadline:
            server.should_exit = True
            await task
            raise AssertionError("uvicorn did not start within timeout")
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


class SearchSettingsBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self._servers: list[tuple[httpx.AsyncClient, uvicorn.Server, asyncio.Task]] = []
        self._stores: list[NotificationStore] = []
        self._event_counter = 0

    async def asyncTearDown(self) -> None:
        while self._servers:
            await self._stop_server(*self._servers.pop())
        while self._stores:
            self._stores.pop().close()
        self.temp_dir.cleanup()

    async def _launch(self, settings, provider, line, clock=None):
        notification_store = NotificationStore(settings.state_path)
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            store=notification_store,
            start_scheduler=False,
            clock=clock or (lambda: NOW),
        )
        server, task, port = await _start_server(app)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
        self._servers.append((client, server, task))
        return app, client

    @staticmethod
    async def _stop_server(client, server, task) -> None:
        await client.aclose()
        server.should_exit = True
        await task

    def _new_line_service(
        self,
        settings,
        provider,
        *,
        line: FakeLineClient | None = None,
        telegram: FakeTelegramClient | None = None,
        clock=None,
    ):
        store = NotificationStore(settings.state_path)
        self._stores.append(store)
        line_client = line or FakeLineClient()
        telegram_client = telegram or FakeTelegramClient()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter(
                {
                    LINE_CHANNEL: line_client,
                    TELEGRAM_CHANNEL: telegram_client,
                }
            ),
            store,
            clock=clock or (lambda: NOW),
        )
        return service, store, line_client, telegram_client

    async def _post_events(self, client, settings, events) -> int:
        body = json.dumps({"events": events}, ensure_ascii=False).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                settings.line_channel_secret.encode(),
                body,
                hashlib.sha256,
            ).digest()
        ).decode()
        response = await client.post(
            "/webhook",
            content=body,
            headers={
                "x-line-signature": signature,
                "content-type": "application/json",
            },
        )
        return response.status_code

    def _event(self, user_id: str, text: str) -> dict:
        self._event_counter += 1
        event_id = f"event-{self._event_counter}"
        return {
            "type": "message",
            "webhookEventId": event_id,
            "replyToken": f"{event_id}-reply",
            "source": {"type": "user", "userId": user_id},
            "message": {"id": event_id, "type": "text", "text": text},
        }

    def _postback_event(
        self, user_id: str, data: str, date_value: str
    ) -> dict:
        self._event_counter += 1
        event_id = f"pb-{self._event_counter}"
        return {
            "type": "postback",
            "webhookEventId": event_id,
            "replyToken": f"{event_id}-reply",
            "source": {"type": "user", "userId": user_id},
            "postback": {"data": data, "params": {"date": date_value}},
        }

    async def _post_event(self, client, settings, user_id, text) -> int:
        return await self._post_events(
            client, settings, [self._event(user_id, text)]
        )

    async def _command(self, client, settings, line, user_id, text) -> None:
        line.reply_event.clear()
        expected = len(line.reply_requests) + 1
        self.assertEqual(
            await self._post_event(client, settings, user_id, text), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) < expected:
            await asyncio.sleep(0)

    async def _postback(
        self,
        client,
        settings,
        line,
        user_id,
        data,
        date_value,
    ) -> None:
        line.reply_event.clear()
        expected = len(line.reply_requests) + 1
        self.assertEqual(
            await self._post_events(
                client,
                settings,
                [self._postback_event(user_id, data, date_value)],
            ),
            200,
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) < expected:
            await asyncio.sleep(0)

    async def _silent_event(self, client, settings, line, user_id, text) -> None:
        line.reply_event.clear()
        replies_before = len(line.reply_requests)
        pushes_before = len(line.push_requests)
        self.assertEqual(
            await self._post_event(client, settings, user_id, text), 200
        )
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(line.reply_event.wait(), timeout=0.15)
        self.assertEqual(len(line.reply_requests), replies_before)
        self.assertEqual(len(line.push_requests), pushes_before)

    async def _immediate_query_ack_then_push(
        self, client, settings, line, user_id
    ) -> None:
        line.reply_event.clear()
        line.push_event.clear()
        expected_replies = len(line.reply_requests) + 1
        expected_pushes = len(line.push_requests) + 1
        self.assertEqual(
            await self._post_event(client, settings, user_id, "/query"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        await asyncio.wait_for(line.push_event.wait(), timeout=2)
        while (
            len(line.reply_requests) < expected_replies
            or len(line.push_requests) < expected_pushes
        ):
            await asyncio.sleep(0)

    async def _cached_query_reply(self, client, settings, line, user_id):
        line.reply_event.clear()
        expected_replies = len(line.reply_requests) + 1
        pushes_before = len(line.push_requests)
        self.assertEqual(
            await self._post_event(client, settings, user_id, "/query"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) < expected_replies:
            await asyncio.sleep(0)
        self.assertEqual(len(line.push_requests), pushes_before)
        return line.reply_requests[-1][1][0]

    @staticmethod
    def _line_menu_payload(line: FakeLineClient) -> dict:
        return _message_objects(line.reply_requests[-1][1])[0]

    @classmethod
    def _line_menu_buttons(cls, line: FakeLineClient) -> list[tuple[str, str]]:
        payload = cls._line_menu_payload(line)
        return [
            (node["action"]["label"], node["action"]["text"])
            for node in payload["contents"]["body"]["contents"]
            if node.get("type") == "button"
        ]

    @staticmethod
    def _line_picker_action(line: FakeLineClient) -> dict:
        payload = _message_objects(line.reply_requests[-1][1])[0]
        items = payload["quickReply"]["items"]
        assert len(items) == 8
        assert items[0]["action"]["label"] == "指令說明"
        assert items[1]["action"]["type"] == "datetimepicker"
        return items[1]["action"]

    @staticmethod
    def _line_quick_reply_items(line: FakeLineClient) -> list[dict]:
        payload = _message_objects(line.reply_requests[-1][1])[0]
        return payload["quickReply"]["items"]

    async def _telegram_send(
        self,
        service,
        settings,
        telegram: FakeTelegramClient,
        chat_id,
        text: str,
    ) -> None:
        self._event_counter += 1
        event = normalize_update(
            {
                "update_id": self._event_counter,
                "message": {
                    "chat": {"id": chat_id, "type": "private"},
                    "text": text,
                },
            },
            settings,
        )
        self.assertIsNotNone(event)
        await service.handle_inbound(event)

    async def test_AC_A2_A4_A18_commands_long_range_cache_and_restart_persistence(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)

        await self._command(client, settings, line, "U-a", "/destination kix")
        self.assertIn("KIX", line.reply_requests[-1][1][0].text)
        await self._command(
            client, settings, line, "U-a", "/dates 2027-01-01 2027-03-01"
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 1, 1),
                date_end=date(2027, 3, 1),
            ),
        )
        await self._command(
            client, settings, line, "U-b", "/dates 2027-02-08 2027-02-14"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 14)
            ),
        )
        self.assertIn("回程日期設為 2027-02-14", line.reply_requests[-1][1][0].text)

        # Retired /days is silently ignored and does not change settings.
        for text in ("/days 8", "/days", "/days 1"):
            with self.subTest(text=text):
                await self._silent_event(
                    client, settings, line, "U-a", text
                )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 1, 1),
                date_end=date(2027, 3, 1),
            ),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(app.state.store.search_count(NOW.date()), 0)

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        a_result = line.push_requests[-1][1][0]
        a_text = message_text_content(a_result)
        self.assertIn("TPE ⇄ KIX", a_text)
        self.assertIn("去程 2027-01-01", a_text)
        self.assertIn("回程 2027-03-01", a_text)
        self.assertEqual(len(provider.plans), 1)
        plan_a = provider.plans[0]
        self.assertEqual(plan_a.destination, "KIX")
        self.assertEqual(plan_a.date_start, date(2027, 1, 1))
        self.assertEqual(plan_a.date_end, date(2027, 3, 1))
        self.assertEqual(plan_a.departure_dates, (date(2027, 1, 1),))
        self.assertEqual(plan_a.airlines, DEFAULT_CONFIG_AIRLINES)

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-b"
        )
        b_result = line.push_requests[-1][1][0]
        b_text = message_text_content(b_result)
        self.assertIn("TPE ⇄ FUK", b_text)
        self.assertIn("去程 2027-02-08", b_text)
        self.assertIn("回程 2027-02-14", b_text)
        self.assertEqual(len(provider.plans), 2)
        plan_b = provider.plans[1]
        self.assertEqual(plan_b.date_start, date(2027, 2, 8))
        self.assertEqual(plan_b.date_end, date(2027, 2, 14))
        self.assertEqual(plan_b.departure_dates, (date(2027, 2, 8),))

        # Same criteria cache hit for U-a: direct reply, no push/provider/quota.
        cached = await self._cached_query_reply(
            client, settings, line, "U-a"
        )
        self.assertEqual(cached, a_result)
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(app.state.store.search_count(NOW.date()), 2)

        await self._stop_server(*self._servers.pop())
        provider2 = SearchSettingsProvider()
        line2 = FakeLineClient()
        app2, client2 = await self._launch(settings, provider2, line2)
        await self._command(client2, settings, line2, "U-a", "/dates")
        self.assertIn(
            "目前出發日期：2027-01-01（回程日期：2027-03-01）。",
            line2.reply_requests[-1][1][0].text,
        )
        await self._command(client2, settings, line2, "U-a", "/destination")
        self.assertIn("KIX", line2.reply_requests[-1][1][0].text)
        await self._command(client2, settings, line2, "U-b", "/dates")
        self.assertIn(
            "目前出發日期：2027-02-08（回程日期：2027-02-14）。",
            line2.reply_requests[-1][1][0].text,
        )
        await self._command(client2, settings, line2, "U-a", "/reset")
        reset_text = line2.reply_requests[-1][1][0].text
        self.assertEqual(
            reset_text,
            "已重設個人設定。\n"
            "目的地：FUK\n"
            "出發日期：2026-12-15\n"
            "回程日期：2026-12-22\n"
            "每日推播：已關閉",
        )
        self.assertNotIn("天", reset_text)
        self.assertNotIn("trip", reset_text)
        self.assertEqual(
            app2.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        await self._immediate_query_ack_then_push(
            client2, settings, line2, "U-a"
        )
        plan_reset = provider2.plans[-1]
        self.assertEqual(plan_reset.destination, "FUK")
        self.assertEqual(plan_reset.date_start, date(2026, 12, 15))
        self.assertEqual(plan_reset.date_end, date(2026, 12, 22))
        self.assertEqual(plan_reset.departure_dates, (date(2026, 12, 15),))
        self.assertEqual(plan_reset.airlines, DEFAULT_CONFIG_AIRLINES)
        self.assertIn(
            "回程 2026-12-22",
            message_text_content(line2.push_requests[-1][1][0]),
        )

    async def test_AC_A1_A3_default_dates_validation_and_next_day_recalculation(
        self,
    ) -> None:
        settings = make_settings(
            self.root,
            daily_search_limit=20,
            rate_limit_max_queries=20,
        )
        clock_now = [NOW]
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(
            settings,
            provider,
            line,
            clock=lambda: clock_now[0],
        )

        await self._command(client, settings, line, "U-a", "/dates")
        dates_text = line.reply_requests[-1][1][0].text
        self.assertIn(
            "目前出發日期：2026-12-15（回程日期：2026-12-22）", dates_text
        )
        self.assertNotIn("天數", dates_text)
        self.assertNotIn("14 天", dates_text)

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        push_text = message_text_content(line.push_requests[-1][1][0])
        self.assertIn("去程 2026-12-15", push_text)
        self.assertIn("回程 2026-12-22", push_text)
        self.assertEqual(len(provider.plans), 1)
        default_plan = provider.plans[0]
        self.assertEqual(default_plan.date_start, date(2026, 12, 15))
        self.assertEqual(default_plan.date_end, date(2026, 12, 22))
        self.assertEqual(default_plan.departure_dates, (date(2026, 12, 15),))
        self.assertEqual(app.state.store.search_count(NOW.date()), 1)

        saved_before = app.state.store.get_user_search_settings("line:U-a")
        plans_before = len(provider.plans)
        quota_before = app.state.store.search_count(NOW.date())
        for text, expected in (
            ("/dates 2027-01-10 2027-01-09", "出發日不得晚於回程日。"),
            ("/dates 2026-12-13 2026-12-20", "出發日不得早於今天。"),
            ("/dates 2026/12/15 2026-12-20", "日期格式需為 YYYY-MM-DD。"),
            ("/dates 2026-02-30 2026-03-01", "日期格式需為 YYYY-MM-DD。"),
        ):
            with self.subTest(text=text):
                await self._command(client, settings, line, "U-a", text)
                self.assertEqual(
                    line.reply_requests[-1][1][0].text, expected
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-a"),
                    saved_before,
                )
                self.assertEqual(len(provider.plans), plans_before)
                self.assertEqual(
                    app.state.store.search_count(NOW.date()), quota_before
                )

        # Today / same-day and today-to-future are accepted.
        await self._command(
            client, settings, line, "U-b", "/dates 2026-12-14 2026-12-14"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(
                date_start=date(2026, 12, 14), date_end=date(2026, 12, 14)
            ),
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-b"
        )
        same_day_plan = provider.plans[-1]
        self.assertEqual(same_day_plan.date_start, date(2026, 12, 14))
        self.assertEqual(same_day_plan.date_end, date(2026, 12, 14))
        self.assertEqual(
            same_day_plan.departure_dates, (date(2026, 12, 14),)
        )
        same_text = message_text_content(line.push_requests[-1][1][0])
        self.assertIn("去程 2026-12-14", same_text)
        self.assertIn("回程 2026-12-14", same_text)

        await self._command(
            client, settings, line, "U-c", "/dates 2026-12-14 2026-12-20"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-c"),
            UserSearchSettings(
                date_start=date(2026, 12, 14), date_end=date(2026, 12, 20)
            ),
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-c"
        )
        today_future_plan = provider.plans[-1]
        self.assertEqual(today_future_plan.date_start, date(2026, 12, 14))
        self.assertEqual(today_future_plan.date_end, date(2026, 12, 20))
        self.assertIn(
            "回程 2026-12-20",
            message_text_content(line.push_requests[-1][1][0]),
        )

        # The next local day recalculates the dynamic default (tomorrow..+7).
        clock_now[0] = datetime(
            2026, 12, 15, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-d"
        )
        next_day_plan = provider.plans[-1]
        self.assertEqual(next_day_plan.date_start, date(2026, 12, 16))
        self.assertEqual(next_day_plan.date_end, date(2026, 12, 23))
        self.assertEqual(
            next_day_plan.departure_dates, (date(2026, 12, 16),)
        )
        next_text = message_text_content(line.push_requests[-1][1][0])
        self.assertIn("去程 2026-12-16", next_text)
        self.assertIn("回程 2026-12-23", next_text)

    async def test_AC_A5_line_interactive_dates_long_range_errors_and_boundaries(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)

        await self._command(client, settings, line, "U-a", "/dates")
        start_text = line.reply_requests[-1][1][0].text
        self.assertIn(
            "目前出發日期：2026-12-15（回程日期：2026-12-22）", start_text
        )
        self.assertIn("請選擇或回覆出發日期", start_text)
        self.assertNotIn("天數", start_text)
        self.assertNotIn("14 天", start_text)
        start_payload = self._line_menu_payload(line)
        expected_start_items = expected_line_command_quick_reply_items()
        expected_start_items.insert(
            1,
            {
                "type": "action",
                "action": {
                    "type": "datetimepicker",
                    "label": "選擇出發日期",
                    "data": "line_settings:dates_start",
                    "mode": "date",
                    "max": "2100-12-30",
                },
            },
        )
        self.assertEqual(
            start_payload["quickReply"]["items"],
            expected_start_items,
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )

        await self._postback(
            client,
            settings,
            line,
            "U-a",
            "line_settings:dates_start",
            "2027-01-01",
        )
        end_text = line.reply_requests[-1][1][0].text
        self.assertIn("出發日期：2027-01-01。", end_text)
        self.assertIn("請選擇或回覆回程日期", end_text)
        self.assertEqual(
            self._line_picker_action(line),
            {
                "type": "datetimepicker",
                "label": "選擇回程日期",
                "data": "line_settings:dates_end",
                "mode": "date",
                "initial": "2027-01-01",
                "min": "2027-01-01",
                "max": "2100-12-31",
            },
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )

        await self._postback(
            client,
            settings,
            line,
            "U-a",
            "line_settings:dates_end",
            "2027-03-01",
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 1, 1), date_end=date(2027, 3, 1)
            ),
        )
        self.assertEqual(
            self._line_quick_reply_items(line),
            expected_line_command_quick_reply_items(),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(app.state.store.search_count(NOW.date()), 0)

        # Manual input supports ranges longer than 14 days.
        await self._command(client, settings, line, "U-a", "/dates")
        await self._command(client, settings, line, "U-a", "2027-02-08")
        self.assertIn(
            "出發日期：2027-02-08。", line.reply_requests[-1][1][0].text
        )
        self.assertEqual(
            self._line_picker_action(line)["max"], "2100-12-31"
        )
        await self._command(client, settings, line, "U-a", "2027-03-08")
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-03-08。",
        )
        saved = UserSearchSettings(
            date_start=date(2027, 2, 8), date_end=date(2027, 3, 8)
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), saved
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        plan = provider.plans[-1]
        self.assertEqual(plan.date_start, date(2027, 2, 8))
        self.assertEqual(plan.date_end, date(2027, 3, 8))
        self.assertEqual(plan.departure_dates, (date(2027, 2, 8),))
        manual_text = message_text_content(line.push_requests[-1][1][0])
        self.assertIn("去程 2027-02-08", manual_text)
        self.assertIn("回程 2027-03-08", manual_text)

        plans_before = len(provider.plans)
        quota_before = app.state.store.search_count(NOW.date())

        await self._command(client, settings, line, "U-a", "/dates")
        await self._command(client, settings, line, "U-a", "2027-03-01")
        await self._command(client, settings, line, "U-a", "2027-02-08")
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "出發日不得晚於回程日。"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), saved
        )
        await self._silent_event(
            client, settings, line, "U-a", "2027-03-10"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), saved
        )

        await self._command(client, settings, line, "U-a", "/dates")
        await self._command(client, settings, line, "U-a", "2026-12-13")
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "出發日不得早於今天。"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), saved
        )
        await self._silent_event(
            client, settings, line, "U-a", "2026-12-20"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), saved
        )

        await self._command(client, settings, line, "U-a", "/dates")
        await self._command(client, settings, line, "U-a", "2027/02/08")
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "日期格式需為 YYYY-MM-DD。"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), saved
        )
        await self._silent_event(
            client, settings, line, "U-a", "2027-02-08"
        )

        for text, expected in (
            ("/dates 2026-12-13 2026-12-20", "出發日不得早於今天。"),
            ("/dates 2027-03-01 2027-02-08", "出發日不得晚於回程日。"),
        ):
            with self.subTest(text=text):
                await self._command(client, settings, line, "U-a", text)
                self.assertEqual(
                    line.reply_requests[-1][1][0].text, expected
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-a"), saved
                )
                self.assertEqual(len(provider.plans), plans_before)
                self.assertEqual(
                    app.state.store.search_count(NOW.date()), quota_before
                )

        # LINE picker boundary: interactive start <= 2100-12-30.
        await self._command(client, settings, line, "U-a", "/dates")
        await self._postback(
            client,
            settings,
            line,
            "U-a",
            "line_settings:dates_start",
            "2100-12-30",
        )
        self.assertEqual(
            self._line_picker_action(line),
            {
                "type": "datetimepicker",
                "label": "選擇回程日期",
                "data": "line_settings:dates_end",
                "mode": "date",
                "initial": "2100-12-30",
                "min": "2100-12-30",
                "max": "2100-12-31",
            },
        )
        await self._postback(
            client,
            settings,
            line,
            "U-a",
            "line_settings:dates_end",
            "2100-12-31",
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2100, 12, 30), date_end=date(2100, 12, 31)
            ),
        )
        boundary_saved = app.state.store.get_user_search_settings("line:U-a")

        await self._command(client, settings, line, "U-a", "/dates")
        await self._command(client, settings, line, "U-a", "2100-12-31")
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "日期超出可選範圍。"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"), boundary_saved
        )
        await self._silent_event(
            client, settings, line, "U-a", "2100-12-31"
        )

        # Direct /dates does not apply the LINE picker range.
        await self._command(
            client,
            settings,
            line,
            "U-a",
            "/dates 2100-12-31 2100-12-31",
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已將出發日期設為 2100-12-31、回程日期設為 2100-12-31。",
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2100, 12, 31), date_end=date(2100, 12, 31)
            ),
        )

    async def test_AC_A4_A5_line_pending_slash_cancel_multi_user_restart(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)

        await self._command(client, settings, line, "U-a", "/dates")
        await self._silent_event(
            client, settings, line, "U-b", "2027-02-08"
        )
        await self._command(client, settings, line, "U-a", "2027-02-08")
        self.assertIn(
            "出發日期：2027-02-08。", line.reply_requests[-1][1][0].text
        )
        await self._command(
            client, settings, line, "U-b", "/dates 2027-03-01 2027-03-07"
        )
        await self._command(client, settings, line, "U-a", "2027-03-07")
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 7)
            ),
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(
                date_start=date(2027, 3, 1), date_end=date(2027, 3, 7)
            ),
        )

        # /days is silent, still cancels pending; next text is ignored.
        await self._command(client, settings, line, "U-a", "/dates")
        await self._silent_event(client, settings, line, "U-a", "/days")
        await self._silent_event(
            client, settings, line, "U-a", "2027-02-08"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 7)
            ),
        )

        # A recognized slash command cancels pending and still runs normally.
        await self._command(client, settings, line, "U-a", "/dates")
        await self._command(client, settings, line, "U-a", "/help")
        self.assertIn("歡迎", line.reply_requests[-1][1][0].text)
        await self._silent_event(
            client, settings, line, "U-a", "2027-02-08"
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 7)
            ),
        )

        # Pending state is memory-only and cleared by restart.
        await self._command(client, settings, line, "U-a", "/dates")
        await self._stop_server(*self._servers.pop())
        provider2 = SearchSettingsProvider()
        line2 = FakeLineClient()
        app2, client2 = await self._launch(settings, provider2, line2)
        await self._silent_event(
            client2, settings, line2, "U-a", "2027-02-08"
        )
        self.assertEqual(
            app2.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 7)
            ),
        )

    async def test_AC_A19_expired_dates_shift_persist_and_leave_today_future(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)
        store = app.state.store
        store.save_user_search_settings(
            "line:U-old",
            UserSearchSettings(
                date_start=date(2026, 11, 20),
                date_end=date(2026, 11, 25),
            ),
            NOW,
        )
        store.save_user_search_settings(
            "line:U-today",
            UserSearchSettings(
                date_start=date(2026, 12, 14),
                date_end=date(2026, 12, 20),
            ),
            NOW,
        )
        store.save_user_search_settings(
            "line:U-future",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
            NOW,
        )

        await self._command(client, settings, line, "U-old", "/dates")
        old_text = line.reply_requests[-1][1][0].text
        self.assertIn(
            "目前出發日期：2026-12-15（回程日期：2026-12-20）", old_text
        )
        self.assertNotIn("天", old_text)
        self.assertEqual(
            store.get_user_search_settings("line:U-old"),
            UserSearchSettings(
                date_start=date(2026, 12, 15), date_end=date(2026, 12, 20)
            ),
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-old"
        )
        plan = provider.plans[-1]
        self.assertEqual(plan.date_start, date(2026, 12, 15))
        self.assertEqual(plan.date_end, date(2026, 12, 20))
        self.assertEqual(plan.departure_dates, (date(2026, 12, 15),))
        self.assertIn(
            "回程 2026-12-20",
            message_text_content(line.push_requests[-1][1][0]),
        )

        await self._command(client, settings, line, "U-today", "/dates")
        self.assertIn(
            "目前出發日期：2026-12-14（回程日期：2026-12-20）",
            line.reply_requests[-1][1][0].text,
        )
        self.assertEqual(
            store.get_user_search_settings("line:U-today"),
            UserSearchSettings(
                date_start=date(2026, 12, 14), date_end=date(2026, 12, 20)
            ),
        )
        await self._command(client, settings, line, "U-future", "/dates")
        self.assertIn(
            "目前出發日期：2027-02-08（回程日期：2027-02-14）",
            line.reply_requests[-1][1][0].text,
        )
        self.assertEqual(
            store.get_user_search_settings("line:U-future"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 14)
            ),
        )

        await self._stop_server(*self._servers.pop())
        provider2 = SearchSettingsProvider()
        line2 = FakeLineClient()
        app2, client2 = await self._launch(settings, provider2, line2)
        await self._command(client2, settings, line2, "U-old", "/dates")
        self.assertIn(
            "目前出發日期：2026-12-15（回程日期：2026-12-20）",
            line2.reply_requests[-1][1][0].text,
        )
        self.assertEqual(
            app2.state.store.get_user_search_settings("line:U-old"),
            UserSearchSettings(
                date_start=date(2026, 12, 15), date_end=date(2026, 12, 20)
            ),
        )
        await self._immediate_query_ack_then_push(
            client2, settings, line2, "U-old"
        )
        self.assertEqual(provider2.plans[-1].date_start, date(2026, 12, 15))
        self.assertEqual(provider2.plans[-1].date_end, date(2026, 12, 20))

    async def test_AC_A6_telegram_dates_direct_errors_pending_restart_isolation(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        service, store, line, telegram = self._new_line_service(
            settings, provider
        )

        await self._telegram_send(service, settings, telegram, 123, "/dates")
        message = telegram.replies[-1][1]
        self.assertIsInstance(message, StatusMessage)
        self.assertEqual(
            message.text,
            "目前出發日期：2026-12-15（回程日期：2026-12-22）。\n"
            "請選擇或回覆出發日期（YYYY-MM-DD）。",
        )
        self.assertNotIn("天數", message.text)
        self.assertNotIn("14 天", message.text)
        markup = message.reply_markup
        assert isinstance(markup, dict)
        self.assertEqual(set(markup), {"inline_keyboard"})
        self.assertNotIn("keyboard", markup)
        rows = markup["inline_keyboard"]
        self.assertEqual(
            [button["text"] for button in rows[0]],
            ["◀", "2026年12月", "▶"],
        )
        self.assertEqual(
            [button["text"] for button in rows[1]],
            ["日", "一", "二", "三", "四", "五", "六"],
        )
        day_buttons = {
            button["text"]: button
            for row in rows[2:]
            for button in row
            if button["text"].isdigit()
        }
        self.assertEqual(
            day_buttons["14"]["callback_data"], "tgd:d:2026-12-14"
        )
        self.assertEqual(day_buttons["13"]["callback_data"], "tgd:x")
        self.assertEqual(store.get_user_search_settings("telegram:123"), UserSearchSettings())

        await self._telegram_send(service, settings, telegram, 123, "2027-01-01")
        end_prompt = telegram.replies[-1][1]
        self.assertIn("出發日期：2027-01-01。", end_prompt.text)
        self.assertIn("請選擇或回覆回程日期", end_prompt.text)
        end_markup = end_prompt.reply_markup
        assert isinstance(end_markup, dict)
        end_buttons = [
            button["text"]
            for row in end_markup["keyboard"]
            for button in row
        ]
        self.assertEqual(end_buttons[0], "2027-01-01")
        self.assertEqual(end_buttons[-1], "2027-01-14")

        await self._telegram_send(service, settings, telegram, 123, "2027-03-01")
        saved_reply = telegram.replies[-1][1]
        self.assertEqual(
            saved_reply.text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        self.assertEqual(saved_reply.reply_markup, {"remove_keyboard": True})
        self.assertEqual(
            store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 1, 1), date_end=date(2027, 3, 1)
            ),
        )
        self.assertEqual(provider.plans, [])

        await self._telegram_send(
            service, settings, telegram, 123, "/dates 2027-02-08 2027-02-14"
        )
        self.assertEqual(
            telegram.replies[-1][1].text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-02-14。",
        )
        direct_saved = UserSearchSettings(
            date_start=date(2027, 2, 8), date_end=date(2027, 2, 14)
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), direct_saved
        )
        await self._telegram_send(
            service, settings, telegram, 123, "/dates 2026-12-13 2026-12-20"
        )
        self.assertEqual(
            telegram.replies[-1][1].text, "出發日不得早於今天。"
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), direct_saved
        )

        # Pending errors clear pending and remove the keyboard.
        await self._telegram_send(service, settings, telegram, 123, "/dates")
        await self._telegram_send(service, settings, telegram, 123, "2027-02-08")
        await self._telegram_send(service, settings, telegram, 123, "2027-02-01")
        error_reply = telegram.replies[-1][1]
        self.assertEqual(error_reply.text, "出發日不得晚於回程日。")
        self.assertEqual(error_reply.reply_markup, {"remove_keyboard": True})
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), direct_saved
        )
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "2027-02-15")
        self.assertEqual(len(telegram.replies), replies_before)
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), direct_saved
        )

        await self._telegram_send(service, settings, telegram, 123, "/dates")
        await self._telegram_send(service, settings, telegram, 123, "2027/02/08")
        self.assertEqual(
            telegram.replies[-1][1].text, "日期格式需為 YYYY-MM-DD。"
        )
        self.assertEqual(
            telegram.replies[-1][1].reply_markup,
            {"remove_keyboard": True},
        )
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "2027-02-08")
        self.assertEqual(len(telegram.replies), replies_before)

        # A slash command cancels pending; retired /days is silent.
        await self._telegram_send(service, settings, telegram, 123, "/dates")
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "/days")
        await self._telegram_send(service, settings, telegram, 123, "2027-02-08")
        self.assertEqual(len(telegram.replies), replies_before)
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), direct_saved
        )

        # Multi-user pending isolation.
        await self._telegram_send(service, settings, telegram, 123, "/dates")
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 456, "2027-02-08")
        self.assertEqual(len(telegram.replies), replies_before)
        await self._telegram_send(service, settings, telegram, 123, "2027-02-08")
        self.assertIn(
            "出發日期：2027-02-08。", telegram.replies[-1][1].text
        )
        await self._telegram_send(
            service, settings, telegram, 456, "/dates 2027-03-01 2027-03-07"
        )
        await self._telegram_send(service, settings, telegram, 123, "2027-03-07")
        self.assertEqual(
            store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 7)
            ),
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:456"),
            UserSearchSettings(
                date_start=date(2027, 3, 1), date_end=date(2027, 3, 7)
            ),
        )

        # Telegram query uses the stored pair.
        await self._telegram_send(service, settings, telegram, 123, "/query")
        self.assertEqual(
            telegram.reply_requests[-1][1][0].text,
            QUERY_IN_PROGRESS_MESSAGE,
        )
        self.assertEqual(len(provider.plans), 1)
        plan = provider.plans[0]
        self.assertEqual(plan.date_start, date(2027, 2, 8))
        self.assertEqual(plan.date_end, date(2027, 3, 7))
        self.assertEqual(plan.departure_dates, (date(2027, 2, 8),))
        push_message = telegram.push_requests[-1][1][0]
        push_text = message_payloads((push_message,))[0]["text"]
        self.assertIn("2027-02-08", push_text)
        self.assertIn("回程 2027-03-07", push_text)

        # Pending is cleared by restart.
        await self._telegram_send(service, settings, telegram, 123, "/dates")
        service2, store2, line2, telegram2 = self._new_line_service(
            settings, provider
        )
        replies_before = len(telegram2.replies)
        await self._telegram_send(
            service2, settings, telegram2, 123, "2027-02-08"
        )
        self.assertEqual(len(telegram2.replies), replies_before)
        self.assertEqual(
            store2.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 7)
            ),
        )

    async def test_AC_A4_telegram_set_my_commands_updated(self) -> None:
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["path"] = request.url.path
            captured["json"] = json.loads(request.content)
            return httpx.Response(200, json={"ok": True, "result": True})

        client = HttpTelegramClient(
            "test-token", transport=httpx.MockTransport(handler)
        )
        try:
            await client.set_my_commands()
        finally:
            await client.close()
        self.assertEqual(captured["path"], "/bottest-token/setMyCommands")
        commands = captured["json"]["commands"]
        names = [command["command"] for command in commands]
        self.assertEqual(
            names,
            [
                "start",
                "query",
                "dates",
                "destination",
                "airlines",
                "notify",
                "reset",
            ],
        )
        self.assertNotIn("days", names)
        descriptions = {
            command["command"]: command["description"]
            for command in commands
        }
        self.assertIn("出發", descriptions["dates"])
        self.assertIn("回程", descriptions["dates"])
        self.assertIn("航空公司", descriptions["airlines"])
        self.assertIn("推播", descriptions["notify"])
        self.assertIn("HH:MM", descriptions["notify"])
        self.assertNotIn("天數", descriptions["dates"])

    async def test_AC_A7_A8_A9_A20_line_airlines_menu_toggle_add_remove_reset(
        self,
    ) -> None:
        settings = make_settings(self.root, airlines=("CI", "BR", "JL"))
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)

        await self._command(client, settings, line, "U-a", "/airlines")
        menu = line.reply_requests[-1][1][0]
        self.assertIsInstance(menu, StatusMessage)
        self.assertIn("目前航空公司：BR、CI、JL", menu.text)
        self.assertIn("至少保留 1 家", menu.text)
        payload = self._line_menu_payload(line)
        self.assertEqual(payload["type"], "flex")
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        self.assertEqual(
            self._line_menu_buttons(line),
            [
                ("✅ BR", "/airlines toggle BR"),
                ("✅ CI", "/airlines toggle CI"),
                ("✅ JL", "/airlines toggle JL"),
                ("新增代碼", "/airlines add"),
                ("重設", "/airlines reset"),
            ],
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )

        await self._command(
            client, settings, line, "U-a", "/airlines toggle JL"
        )
        self.assertIn("目前航空公司：BR、CI", line.reply_requests[-1][1][0].text)
        self.assertIn(("⬜ JL", "/airlines toggle JL"), self._line_menu_buttons(line))
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("BR", "CI"),
        )

        await self._command(
            client, settings, line, "U-a", "/airlines toggle JL"
        )
        self.assertIn(
            "目前航空公司：BR、CI、JL", line.reply_requests[-1][1][0].text
        )
        self.assertIn(("✅ JL", "/airlines toggle JL"), self._line_menu_buttons(line))
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("BR", "CI", "JL"),
        )

        # Add pending accepts arbitrary 2-character alphanumeric codes.
        await self._command(client, settings, line, "U-a", "/airlines add")
        self.assertEqual(line.reply_requests[-1][1][0].text, AIRLINES_ADD_PROMPT)
        self.assertEqual(
            self._line_quick_reply_items(line),
            expected_line_command_quick_reply_items(),
        )
        await self._command(client, settings, line, "U-a", " 9c ")
        added_text = line.reply_requests[-1][1][0].text
        self.assertIn("已新增航空公司 9C。", added_text)
        self.assertIn("目前航空公司：9C、BR、CI、JL", added_text)
        self.assertIn(
            ("✅ 9C", "/airlines toggle 9C"), self._line_menu_buttons(line)
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # Duplicate add does not duplicate entries.
        await self._command(client, settings, line, "U-a", "/airlines add")
        await self._command(client, settings, line, "U-a", "CI")
        self.assertIn(
            "航空公司 CI 已在清單中。", line.reply_requests[-1][1][0].text
        )
        toggle_texts = [text for _, text in self._line_menu_buttons(line)]
        self.assertEqual(toggle_texts.count("/airlines toggle CI"), 1)
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # Invalid add formats (including non-code names) clear pending and
        # leave the list unchanged.
        for raw in ("C", "C1X", "!!", "長榮航空"):
            with self.subTest(raw=raw):
                await self._command(
                    client, settings, line, "U-a", "/airlines add"
                )
                await self._command(client, settings, line, "U-a", raw)
                self.assertEqual(
                    line.reply_requests[-1][1][0].text,
                    "航空公司代碼需為 2 碼英數。",
                )
                self.assertEqual(
                    self._line_menu_payload(line)["type"], "text"
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-a").airlines,
                    ("9C", "BR", "CI", "JL"),
                )
                await self._silent_event(
                    client, settings, line, "U-a", "HO"
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-a").airlines,
                    ("9C", "BR", "CI", "JL"),
                )

        # Slash cancels pending add and is still processed normally/silently.
        await self._command(client, settings, line, "U-a", "/airlines add")
        await self._silent_event(client, settings, line, "U-a", "/days")
        await self._silent_event(client, settings, line, "U-a", "HO")
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("9C", "BR", "CI", "JL"),
        )
        await self._command(client, settings, line, "U-a", "/airlines add")
        await self._command(client, settings, line, "U-a", "/help")
        self.assertIn("歡迎", line.reply_requests[-1][1][0].text)
        await self._silent_event(client, settings, line, "U-a", "HO")
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # Custom code appears as a toggle button and can be removed.
        await self._command(
            client, settings, line, "U-a", "/airlines toggle 9C"
        )
        self.assertIn(
            "目前航空公司：BR、CI、JL", line.reply_requests[-1][1][0].text
        )
        self.assertNotIn(
            "/airlines toggle 9C",
            [text for _, text in self._line_menu_buttons(line)],
        )
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a").airlines,
            ("BR", "CI", "JL"),
        )

        # Cannot remove the last remaining airline (custom-only list).
        app.state.store.save_user_search_settings(
            "line:U-last",
            UserSearchSettings(airlines=("9C",)),
            NOW,
        )
        await self._command(client, settings, line, "U-last", "/airlines")
        self.assertIn(
            "目前航空公司：9C", line.reply_requests[-1][1][0].text
        )
        self.assertEqual(
            self._line_menu_buttons(line),
            [
                ("✅ 9C", "/airlines toggle 9C"),
                ("⬜ BR", "/airlines toggle BR"),
                ("⬜ CI", "/airlines toggle CI"),
                ("⬜ JL", "/airlines toggle JL"),
                ("新增代碼", "/airlines add"),
                ("重設", "/airlines reset"),
            ],
        )
        await self._command(
            client, settings, line, "U-last", "/airlines toggle 9C"
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, AIRLINES_AT_LEAST_ONE_MESSAGE
        )
        self.assertEqual(self._line_menu_payload(line)["type"], "text")
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-last"),
            UserSearchSettings(airlines=("9C",)),
        )
        await self._command(
            client, settings, line, "U-last", "/airlines toggle BR"
        )
        self.assertIn(
            "目前航空公司：9C、BR", line.reply_requests[-1][1][0].text
        )
        await self._command(
            client, settings, line, "U-last", "/airlines reset"
        )
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("已將航空公司清單重設為預設。", reset_text)
        self.assertIn("目前航空公司：BR、CI、JL", reset_text)
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-last"),
            UserSearchSettings(),
        )
        self.assertNotIn(
            "/airlines toggle 9C",
            [text for _, text in self._line_menu_buttons(line)],
        )

        # Users are isolated; overrides persist restart and affect /query.
        await self._command(
            client, settings, line, "U-b", "/airlines toggle CI"
        )
        self.assertIn("目前航空公司：BR、JL", line.reply_requests[-1][1][0].text)
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-b").airlines,
            ("BR", "JL"),
        )
        await self._command(client, settings, line, "U-a", "/airlines")
        self.assertIn(
            "目前航空公司：BR、CI、JL", line.reply_requests[-1][1][0].text
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-b"
        )
        self.assertEqual(provider.plans[-1].airlines, ("BR", "JL"))
        self.assertIn(
            "｜BR", message_text_content(line.push_requests[-1][1][0])
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        self.assertEqual(provider.plans[-1].airlines, ("BR", "CI", "JL"))
        self.assertEqual(len(provider.plans), 2)

        await self._stop_server(*self._servers.pop())
        provider2 = SearchSettingsProvider()
        line2 = FakeLineClient()
        app2, client2 = await self._launch(settings, provider2, line2)
        await self._command(client2, settings, line2, "U-b", "/airlines")
        self.assertIn(
            "目前航空公司：BR、JL", line2.reply_requests[-1][1][0].text
        )
        await self._command(client2, settings, line2, "U-a", "/airlines")
        self.assertIn(
            "目前航空公司：BR、CI、JL", line2.reply_requests[-1][1][0].text
        )
        await self._immediate_query_ack_then_push(
            client2, settings, line2, "U-b"
        )
        self.assertEqual(provider2.plans[-1].airlines, ("BR", "JL"))
        self.assertIn(
            "｜BR", message_text_content(line2.push_requests[-1][1][0])
        )

        # /reset clears destination/dates/airline override and text has no days.
        await self._command(
            client2, settings, line2, "U-b", "/destination kix"
        )
        await self._command(
            client2,
            settings,
            line2,
            "U-b",
            "/dates 2027-02-08 2027-03-01",
        )
        self.assertEqual(
            app2.state.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 3, 1),
                airlines=("BR", "JL"),
            ),
        )
        await self._command(client2, settings, line2, "U-b", "/reset")
        reset_text = line2.reply_requests[-1][1][0].text
        self.assertEqual(
            reset_text,
            "已重設個人設定。\n"
            "目的地：FUK\n"
            "出發日期：2026-12-15\n"
            "回程日期：2026-12-22\n"
            "每日推播：已關閉",
        )
        self.assertNotIn("天", reset_text)
        self.assertEqual(
            app2.state.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(),
        )
        await self._command(client2, settings, line2, "U-b", "/airlines")
        self.assertIn(
            "目前航空公司：BR、CI、JL", line2.reply_requests[-1][1][0].text
        )
        await self._immediate_query_ack_then_push(
            client2, settings, line2, "U-b"
        )
        self.assertEqual(
            provider2.plans[-1].airlines, ("BR", "CI", "JL")
        )

    async def test_AC_A7_A8_telegram_airlines_menu_toggle_add_errors_reset_and_isolation(
        self,
    ) -> None:
        settings = make_settings(self.root, airlines=("CI", "BR", "JL"))
        provider = SearchSettingsProvider()
        service, store, line, telegram = self._new_line_service(
            settings, provider
        )

        await self._telegram_send(service, settings, telegram, 123, "/airlines")
        menu = telegram.replies[-1][1]
        self.assertIsInstance(menu, StatusMessage)
        self.assertIn("目前航空公司：BR、CI、JL", menu.text)
        markup = menu.reply_markup
        assert isinstance(markup, dict)
        buttons = [
            button["text"]
            for row in markup["keyboard"]
            for button in row
        ]
        self.assertEqual(
            buttons,
            [
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), UserSearchSettings()
        )

        await self._telegram_send(
            service, settings, telegram, 123, "/airlines toggle JL"
        )
        self.assertIn(
            "目前航空公司：BR、CI", telegram.replies[-1][1].text
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123").airlines,
            ("BR", "CI"),
        )

        await self._telegram_send(
            service, settings, telegram, 123, "/airlines add"
        )
        self.assertEqual(telegram.replies[-1][1].text, AIRLINES_ADD_PROMPT)
        self.assertEqual(
            telegram.replies[-1][1].reply_markup.get("force_reply"), True
        )
        await self._telegram_send(service, settings, telegram, 123, "9c")
        added = telegram.replies[-1][1]
        self.assertIn("已新增航空公司 9C。", added.text)
        self.assertIn("目前航空公司：9C、BR、CI", added.text)
        added_buttons = [
            button["text"]
            for row in added.reply_markup["keyboard"]
            for button in row
        ]
        self.assertIn("/airlines toggle 9C", added_buttons)
        self.assertEqual(
            store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI"),
        )

        await self._telegram_send(
            service, settings, telegram, 123, "/airlines add"
        )
        await self._telegram_send(service, settings, telegram, 123, "BR")
        self.assertIn(
            "航空公司 BR 已在清單中。", telegram.replies[-1][1].text
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI"),
        )

        await self._telegram_send(
            service, settings, telegram, 123, "/airlines add"
        )
        await self._telegram_send(service, settings, telegram, 123, "!!")
        self.assertEqual(
            telegram.replies[-1][1].text, "航空公司代碼需為 2 碼英數。"
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI"),
        )
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "HO")
        self.assertEqual(len(telegram.replies), replies_before)

        await self._telegram_send(
            service, settings, telegram, 123, "/airlines add"
        )
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "/days")
        await self._telegram_send(service, settings, telegram, 123, "HO")
        self.assertEqual(len(telegram.replies), replies_before)
        self.assertEqual(
            store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI"),
        )

        # Channel isolation: same raw id on LINE and Telegram stays separate.
        await self._telegram_send(
            service, settings, telegram, 123, "/airlines toggle 9C"
        )
        self.assertIn(
            "目前航空公司：BR、CI", telegram.replies[-1][1].text
        )
        line.reply_event.clear()
        self.assertEqual(
            await self._post_line_service_event(
                service, settings, line, "123", "/airlines toggle BR"
            ),
            1,
        )
        self.assertIn(
            "目前航空公司：CI、JL", line.reply_requests[-1][1][0].text
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123").airlines,
            ("BR", "CI"),
        )
        self.assertEqual(
            store.get_user_search_settings("line:123").airlines,
            ("CI", "JL"),
        )
        await self._telegram_send(
            service, settings, telegram, 123, "/airlines reset"
        )
        self.assertIn(
            "已將航空公司清單重設為預設。", telegram.replies[-1][1].text
        )
        self.assertIn(
            "目前航空公司：BR、CI、JL", telegram.replies[-1][1].text
        )
        self.assertEqual(
            store.get_user_search_settings("telegram:123"), UserSearchSettings()
        )

        # Invalid add code and slash cancellation leave list untouched.
        await self._telegram_send(
            service, settings, telegram, 123, "/airlines add"
        )
        await self._telegram_send(service, settings, telegram, 123, "C1X")
        self.assertEqual(
            telegram.replies[-1][1].text, "航空公司代碼需為 2 碼英數。"
        )
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "HO")
        self.assertEqual(len(telegram.replies), replies_before)

        await self._telegram_send(
            service, settings, telegram, 123, "/airlines add"
        )
        replies_before = len(telegram.replies)
        await self._telegram_send(service, settings, telegram, 123, "/days")
        await self._telegram_send(service, settings, telegram, 123, "HO")
        self.assertEqual(len(telegram.replies), replies_before)

        # Restart persistence for airline override.
        await self._telegram_send(
            service, settings, telegram, 456, "/airlines toggle CI"
        )
        service2, store2, line2, telegram2 = self._new_line_service(
            settings, provider
        )
        await self._telegram_send(
            service2, settings, telegram2, 456, "/airlines"
        )
        self.assertIn(
            "目前航空公司：BR、JL", telegram2.replies[-1][1].text
        )
        self.assertEqual(
            store2.get_user_search_settings("telegram:456").airlines,
            ("BR", "JL"),
        )
        await self._telegram_send(
            service2, settings, telegram2, 456, "/reset"
        )
        self.assertEqual(
            store2.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )

    async def _post_line_service_event(
        self,
        service,
        settings,
        line: FakeLineClient,
        user_id: str,
        text: str,
    ) -> int:
        from travelbot.bot.base import InboundEvent, Recipient, ReplyTarget

        replies_before = len(line.replies)
        await service.handle_inbound(
            InboundEvent(
                recipient=Recipient(LINE_CHANNEL, user_id),
                target=ReplyTarget(
                    f"reply-{len(line.replies)}", channel=LINE_CHANNEL
                ),
                kind="message",
                text=text,
            )
        )
        return len(line.replies) - replies_before

    async def test_AC_A9_A18_daily_push_groups_by_date_and_airlines_failure_isolation(
        self,
    ) -> None:
        settings = make_settings(self.root, airlines=("CI", "BR", "JL"))
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)
        for user_id in ("U-a", "U-b", "U-c"):
            await self._command(
                client,
                settings,
                line,
                user_id,
                "/dates 2027-02-08 2027-02-21",
            )
        await self._command(
            client, settings, line, "U-a", "/airlines toggle BR"
        )
        await self._command(
            client, settings, line, "U-c", "/airlines toggle BR"
        )
        for user_id in ("U-a", "U-b", "U-c"):
            app.state.store.save_notify_setting(
                f"line:{user_id}", "09:00", NOW.date(), NOW
            )

        result = await app.state.service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(
            [plan.airlines for plan in provider.plans],
            [("CI", "JL"), ("BR", "CI", "JL")],
        )
        for plan in provider.plans:
            self.assertEqual(plan.date_start, date(2027, 2, 8))
            self.assertEqual(plan.date_end, date(2027, 2, 21))
            self.assertEqual(plan.departure_dates, (date(2027, 2, 8),))
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-c", "U-b"],
        )
        by_recipient = {
            recipient: messages[0] for recipient, messages in line.push_requests
        }
        self.assertEqual(by_recipient["U-a"], by_recipient["U-c"])
        a_text = message_text_content(by_recipient["U-a"])
        b_text = message_text_content(by_recipient["U-b"])
        self.assertIn("TPE ⇄ FUK", a_text)
        self.assertIn("回程 2027-02-21", a_text)
        self.assertIn("｜CI", a_text)
        self.assertIn("TPE ⇄ FUK", b_text)
        self.assertIn("回程 2027-02-21", b_text)
        self.assertIn("｜BR", b_text)
        await self._stop_server(*self._servers.pop())

        failure_root = self.root / "failure"
        failure_root.mkdir()
        failing_settings = make_settings(
            failure_root, airlines=("CI", "BR", "JL")
        )
        failing_provider = SearchSettingsProvider(
            fail_predicate=lambda plan: plan.destination == "FUK"
        )
        failing_line = FakeLineClient()
        app2, client2 = await self._launch(
            failing_settings, failing_provider, failing_line
        )
        app2.state.store.register_recipient("line", "U-b", NOW)
        await self._command(
            client2,
            failing_settings,
            failing_line,
            "U-a",
            "/destination kix",
        )
        for user_id in ("U-a", "U-b"):
            app2.state.store.save_notify_setting(
                f"line:{user_id}", "09:00", NOW.date(), NOW
            )
        result2 = await app2.state.service.run_daily_search(NOW)
        self.assertEqual(result2.status, "notified_partial")
        self.assertEqual(len(failing_provider.plans), 2)
        self.assertEqual(
            [recipient for recipient, _ in failing_line.push_requests], ["U-a"]
        )

    async def test_AC_A1_A8_per_user_destination_dates_and_daily_grouping(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)
        for user_id, destination in (("U-a", "kix"), ("U-c", "KIX")):
            await self._command(
                client, settings, line, user_id, f"/destination {destination}"
            )
            await self._command(
                client,
                settings,
                line,
                user_id,
                "/dates 2027-02-08 2027-03-01",
            )
        await self._command(
            client,
            settings,
            line,
            "U-b",
            "/dates 2027-02-08 2027-03-01",
        )
        for user_id in ("U-a", "U-b", "U-c"):
            app.state.store.save_notify_setting(
                f"line:{user_id}", "09:00", NOW.date(), NOW
            )
        result = await app.state.service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(
            [plan.destination for plan in provider.plans], ["KIX", "FUK"]
        )
        for plan in provider.plans:
            self.assertEqual(plan.date_start, date(2027, 2, 8))
            self.assertEqual(plan.date_end, date(2027, 3, 1))
            self.assertEqual(plan.departure_dates, (date(2027, 2, 8),))
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-c", "U-b"],
        )
        by_recipient = {
            recipient: messages[0] for recipient, messages in line.push_requests
        }
        self.assertEqual(by_recipient["U-a"], by_recipient["U-c"])
        self.assertIn("TPE ⇄ KIX", message_text_content(by_recipient["U-a"]))
        self.assertIn("回程 2027-03-01", message_text_content(by_recipient["U-a"]))
        self.assertIn("TPE ⇄ FUK", message_text_content(by_recipient["U-b"]))
        self.assertIn("回程 2027-03-01", message_text_content(by_recipient["U-b"]))

    async def test_AC_A3_A18_cache_key_by_airlines_and_date_pair(self) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)
        await self._command(
            client, settings, line, "U-a", "/dates 2027-02-08 2027-02-14"
        )
        await self._command(
            client, settings, line, "U-b", "/dates 2027-02-08 2027-02-14"
        )
        await self._command(
            client, settings, line, "U-b", "/airlines toggle JL"
        )

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        self.assertEqual(len(provider.plans), 1)
        first_plan = provider.plans[0]
        self.assertEqual(first_plan.date_start, date(2027, 2, 8))
        self.assertEqual(first_plan.date_end, date(2027, 2, 14))
        self.assertEqual(first_plan.airlines, DEFAULT_CONFIG_AIRLINES)
        self.assertNotIn("trip_days", first_plan.__dataclass_fields__)

        cached = await self._cached_query_reply(
            client, settings, line, "U-a"
        )
        self.assertIsInstance(cached, CarouselMessage)
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(app.state.store.search_count(NOW.date()), 1)

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-b"
        )
        self.assertEqual(len(provider.plans), 2)
        second_plan = provider.plans[1]
        self.assertEqual(second_plan.date_start, date(2027, 2, 8))
        self.assertEqual(second_plan.date_end, date(2027, 2, 14))
        self.assertEqual(
            second_plan.airlines, ("BR", "CI", "CX", "IT", "JX")
        )
        self.assertNotEqual(first_plan.airlines, second_plan.airlines)
        self.assertEqual(app.state.store.search_count(NOW.date()), 2)

        await self._command(
            client, settings, line, "U-a", "/dates 2027-02-09 2027-02-14"
        )
        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        self.assertEqual(len(provider.plans), 3)
        third_plan = provider.plans[2]
        self.assertEqual(third_plan.date_start, date(2027, 2, 9))
        self.assertEqual(third_plan.date_end, date(2027, 2, 14))
        self.assertEqual(app.state.store.search_count(NOW.date()), 3)
        await self._cached_query_reply(client, settings, line, "U-a")
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(app.state.store.search_count(NOW.date()), 3)

    async def test_AC7_AC8_AC9_ack_order_failure_and_direct_statuses(self) -> None:
        settings = make_settings(
            self.root,
            daily_search_limit=1,
        )
        provider = BlockingProvider()
        line = GatedReplyLine()
        app, client = await self._launch(settings, provider, line)

        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/query"), 200
        )
        await asyncio.wait_for(line.reply_started.wait(), timeout=2)
        for _ in range(5):
            await asyncio.sleep(0)
        # The provider must not start until the ACK reply finishes.
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        line.release_reply.set()
        await asyncio.wait_for(provider.started.wait(), timeout=2)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(line.push_requests, [])
        provider.release.set()
        await asyncio.wait_for(line.push_event.wait(), timeout=2)
        self.assertIn(
            "回程 2026-12-22", message_text_content(line.push_requests[-1][1][0])
        )

        # Same criteria cache hit: direct reply, no ACK and no push.
        line.reply_event.clear()
        pushes_before = len(line.push_requests)
        replies_before = len(line.reply_requests)
        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/query"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) == replies_before:
            await asyncio.sleep(0)
        self.assertIsInstance(line.reply_requests[-1][1][0], CarouselMessage)
        self.assertEqual(len(line.push_requests), pushes_before)

        # A different date pair has no cache and the daily quota of 1 is spent:
        # direct quota reply, no ACK, no push.
        app.state.service.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 14)
            ),
            NOW,
        )
        line.reply_event.clear()
        replies_before = len(line.reply_requests)
        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/query"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) == replies_before:
            await asyncio.sleep(0)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUOTA_EXHAUSTED_MESSAGE
        )
        self.assertEqual(len(line.push_requests), pushes_before)
        await self._stop_server(*self._servers.pop())

        # ACK reply failure logs a warning and still pushes the result.
        failure_root = self.root / "ack-failure"
        failure_root.mkdir()
        failure_settings = make_settings(failure_root)
        failure_line = FakeLineClient()
        failure_line.fail_reply_request_at = 1
        failure_provider = SearchSettingsProvider()
        _, client2 = await self._launch(
            failure_settings, failure_provider, failure_line
        )
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            self.assertEqual(
                await self._post_event(
                    client2, failure_settings, "U-a", "/query"
                ),
                200,
            )
            await asyncio.wait_for(failure_line.push_event.wait(), timeout=2)
        self.assertTrue(
            any(
                "in-progress ACK failed" in record.getMessage()
                for record in logs.records
            )
        )
        self.assertIn(
            "回程 2026-12-22",
            message_text_content(failure_line.push_requests[-1][1][0]),
        )


    async def test_AC_B2_B3_B6_B10_notify_http_telegram_pending_and_restart(
        self,
    ) -> None:
        settings = make_settings(self.root)
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)

        await self._command(client, settings, line, "U-a", "/help")
        help_text = line.reply_requests[-1][1][0].text
        self.assertIn("/notify", help_text)
        self.assertIn("HH:MM", help_text)
        self.assertIn("off", help_text)
        self.assertNotIn("/days", help_text)
        self.assertEqual(
            self._line_quick_reply_items(line),
            expected_line_command_quick_reply_items(),
        )

        await self._command(client, settings, line, "U-a", "/notify")
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "目前每日推播：關閉"
        )
        self.assertEqual(
            self._line_quick_reply_items(line),
            expected_line_command_quick_reply_items(),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(app.state.store.search_count(NOW.date()), 0)

        await self._command(client, settings, line, "U-a", "/notify 24:00")
        self.assertIn("用法：/notify", line.reply_requests[-1][1][0].text)
        self.assertFalse(
            app.state.store.get_notify_setting("line:U-a").enabled
        )

        await self._command(client, settings, line, "U-a", "/notify 21:30")
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已開啟每日推播：每日 21:30。",
        )
        saved = app.state.store.get_notify_setting("line:U-a")
        self.assertTrue(saved.enabled)
        self.assertEqual(saved.daily_time, "21:30")
        self.assertEqual(saved.start_date, NOW.date())

        await self._command(client, settings, line, "U-a", "/notify")
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "目前每日推播：開啟（每日 21:30）",
        )

        # /notify cancels a pending airline add without consuming it.
        await self._command(client, settings, line, "U-a", "/airlines add")
        await self._command(client, settings, line, "U-a", "/notify")
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "目前每日推播：開啟（每日 21:30）",
        )
        await self._silent_event(client, settings, line, "U-a", "CX")
        self.assertIsNone(
            app.state.store.get_user_search_settings("line:U-a").airlines
        )

        # /reset clears both search and notify settings.
        await self._command(client, settings, line, "U-a", "/destination kix")
        await self._command(client, settings, line, "U-a", "/dates 2027-02-08 2027-02-14")
        await self._command(client, settings, line, "U-a", "/reset")
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("天", reset_text)
        self.assertEqual(
            app.state.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertFalse(
            app.state.store.get_notify_setting("line:U-a").enabled
        )
        await self._command(client, settings, line, "U-a", "/notify")
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "目前每日推播：關閉"
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(app.state.store.search_count(NOW.date()), 0)

        await self._command(client, settings, line, "U-a", "/notify 21:30")
        await self._stop_server(*self._servers.pop())
        provider2 = SearchSettingsProvider()
        line2 = FakeLineClient()
        app2, client2 = await self._launch(settings, provider2, line2)
        await self._command(client2, settings, line2, "U-a", "/notify")
        self.assertEqual(
            line2.reply_requests[-1][1][0].text,
            "目前每日推播：開啟（每日 21:30）",
        )
        await self._stop_server(*self._servers.pop())

        # Telegram /start welcome and /notify with @botname; LINE and
        # Telegram keep independent settings even with the same raw id.
        tg_root = self.root / "telegram-notify"
        tg_root.mkdir()
        tg_settings = make_settings(tg_root)
        service, store, line_t, telegram_t = self._new_line_service(
            tg_settings, SearchSettingsProvider()
        )
        await self._telegram_send(service, tg_settings, telegram_t, 123, "/start")
        welcome = telegram_t.replies[-1][1]
        self.assertIn("歡迎", welcome.text)
        self.assertIn("/notify", welcome.text)
        self.assertIn("HH:MM", welcome.text)
        self.assertIn("off", welcome.text)
        self.assertNotIn("/days", welcome.text)

        await self._telegram_send(service, tg_settings, telegram_t, 123, "/notify")
        self.assertEqual(telegram_t.replies[-1][1].text, "目前每日推播：關閉")
        await self._telegram_send(
            service, tg_settings, telegram_t, 123, "/notify@mybot 21:30"
        )
        self.assertEqual(
            telegram_t.replies[-1][1].text,
            "已開啟每日推播：每日 21:30。",
        )
        await self._telegram_send(
            service, tg_settings, telegram_t, 123, "/notify OFF"
        )
        self.assertIn(
            "用法：/notify", telegram_t.replies[-1][1].text
        )
        self.assertEqual(
            store.get_notify_setting("telegram:123").daily_time, "21:30"
        )

        await self._post_line_service_event(
            service, tg_settings, line_t, "123", "/notify 09:00"
        )
        self.assertEqual(
            store.get_notify_setting("line:123").daily_time, "09:00"
        )
        self.assertEqual(
            store.get_notify_setting("telegram:123").daily_time, "21:30"
        )
        await self._telegram_send(
            service, tg_settings, telegram_t, 123, "/notify off"
        )
        self.assertFalse(
            store.get_notify_setting("telegram:123").enabled
        )
        self.assertEqual(
            store.get_notify_setting("line:123").daily_time, "09:00"
        )


if __name__ == "__main__":
    unittest.main()
