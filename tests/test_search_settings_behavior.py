"""Real-socket smoke tests for search/notify settings.

Retained from the previous full behavior layer: this file now keeps only a
single end-to-end smoke over a real uvicorn socket (signed LINE webhook,
real SQLite, in-process fakes for provider/transports). The detailed
per-AC matrices live in test_service.py / test_line_interactive_settings.py
/ test_telegram.py; per-command contract checks live in test_commands.py.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from datetime import datetime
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
)
from travelbot.api import create_app
from travelbot.bot.base import (
    LINE_CHANNEL,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.bot.line import _message_objects
from travelbot.bot.telegram import normalize_update
from travelbot.models import UserSearchSettings
from travelbot.service import TravelBotService
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


class SearchSettingsProvider:
    configured = True

    def __init__(self) -> None:
        self.plans = []

    async def search(self, criteria, *, now):
        self.plans.append(criteria)
        code = criteria.airlines[0]
        return (
            make_date_result(
                criteria.date_start,
                return_date=criteria.date_end,
                offers=(
                    make_offer(
                        origin=criteria.origin,
                        destination=criteria.destination,
                        departure_date=criteria.date_start,
                        return_date=criteria.date_end,
                        airline=code,
                        airline_code=code,
                    ),
                ),
            ),
        )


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
