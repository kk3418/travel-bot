from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import httpx

from tests.helpers import (
    NOW,
    FakeLineClient,
    FakeTelegramClient,
    launch_uvicorn,
    make_settings,
    sign_line_webhook,
)
from travelbot.api import create_app
from travelbot.bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.bot.message import StatusMessage
from travelbot.bot.rich_menu import build_rich_menu_payload
from travelbot.provider import UnconfiguredFlightProvider


class ChatSettingsRecoveryBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.current = NOW
        self.settings = make_settings(self.root, telegram_bot_token="")
        self.line = FakeLineClient()
        self.telegram = FakeTelegramClient()
        app = create_app(
            self.settings,
            provider=UnconfiguredFlightProvider(),
            transport=TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            start_scheduler=False,
            clock=lambda: self.current,
            provision_line_menu=False,
        )
        self.app = app
        self.service = app.state.service
        self.store = app.state.store
        self.server, self.server_task, port = await launch_uvicorn(app)
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=5.0
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.server.should_exit = True  # type: ignore[attr-defined]
        await asyncio.wait_for(self.server_task, timeout=5)
        await self.service.transport.close()
        self.temp_dir.cleanup()

    def _short_token_count(self) -> int:
        with self.store._lock:
            return int(
                self.store._connection.execute(
                    "SELECT COUNT(*) FROM line_web_short_tokens"
                ).fetchone()[0]
            )

    async def _exchange(self, token: str) -> httpx.Response:
        return await self.client.post(
            "/api/line-web/token/exchange", json={"token": token}
        )

    async def test_line_rich_menu_settings_recovers_and_expires_at_30m(self) -> None:
        payload = build_rich_menu_payload()
        self.assertEqual(
            [
                area["action"]["text"]  # type: ignore[index]
                for area in payload["areas"]  # type: ignore[union-attr]
            ],
            ["/result", "/settings"],
        )
        settings_text = payload["areas"][1]["action"]["text"]  # type: ignore[index]
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "evt-behavior-settings",
                        "replyToken": "rt-behavior-settings",
                        "source": {"type": "user", "userId": "U-journey"},
                        "message": {
                            "id": "m-behavior-settings",
                            "type": "text",
                            "text": settings_text,
                        },
                    }
                ]
            }
        ).encode("utf-8")
        self.assertEqual(self._short_token_count(), 0)
        response = await self.client.post(
            "/webhook",
            content=body,
            headers=sign_line_webhook(body, self.settings.line_channel_secret),
        )
        self.assertEqual(response.status_code, 200)
        for _ in range(200):
            if self.line.replies:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(self.line.replies), 1)
        self.assertEqual(self._short_token_count(), 1)
        with self.store._lock:
            row = self.store._connection.execute(
                "SELECT user_key, expires_at_us FROM line_web_short_tokens"
            ).fetchone()
        self.assertEqual(row["user_key"], "line:U-journey")
        self.assertEqual(
            row["expires_at_us"],
            int((NOW + timedelta(minutes=30)).timestamp() * 1_000_000),
        )
        render_request = self.line.rendered_reply_requests[0][0]
        self.assertNotIn("quickReply", render_request)
        message = self.line.replies[0][1]
        self.assertTrue(
            message.line_help_uri.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        short_token = message.line_help_uri.split("#token=", 1)[1]
        exchanged = await self._exchange(short_token)
        self.assertEqual(exchanged.status_code, 200)
        long_token = exchanged.json()["token"]
        loaded = await self.client.get(
            "/api/line-web/settings",
            headers={"Authorization": f"Bearer {long_token}"},
        )
        self.assertEqual(loaded.status_code, 200)
        reused = await self._exchange(short_token)
        self.assertEqual(reused.status_code, 401)

        # An old URL expires after 30 minutes and does not auto-renew.
        body2 = body.replace(b"evt-behavior-settings", b"evt-behavior-settings-2")
        body2 = body2.replace(b"rt-behavior-settings", b"rt-behavior-settings-2")
        self.line.replies.clear()
        response2 = await self.client.post(
            "/webhook",
            content=body2,
            headers=sign_line_webhook(body2, self.settings.line_channel_secret),
        )
        self.assertEqual(response2.status_code, 200)
        for _ in range(200):
            if self.line.replies:
                break
            await asyncio.sleep(0.01)
        expired_token = self.line.replies[0][1].line_help_uri.split(
            "#token=", 1
        )[1]
        self.current = NOW + timedelta(minutes=30)
        expired = await self._exchange(expired_token)
        self.assertEqual(expired.status_code, 401)
        self.assertEqual(expired.json(), {"error": "invalid_token"})

        # Removed /help is silent and does not register the sender.
        help_body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "evt-behavior-help-old",
                        "replyToken": "rt-behavior-help-old",
                        "source": {"type": "user", "userId": "U-help-old"},
                        "message": {
                            "id": "m-behavior-help-old",
                            "type": "text",
                            "text": "/help",
                        },
                    }
                ]
            }
        ).encode("utf-8")
        replies_before = len(self.line.reply_requests)
        await self.client.post(
            "/webhook",
            content=help_body,
            headers=sign_line_webhook(help_body, self.settings.line_channel_secret),
        )
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.line.reply_requests), replies_before)
        self.assertNotIn(("line", "U-help-old"), self.store.list_recipients())

    async def test_telegram_welcome_button_only_and_30m_exchange(self) -> None:
        self.assertEqual(self._short_token_count(), 0)
        await self.service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="welcome",
            )
        )
        self.assertEqual(self._short_token_count(), 1)
        with self.store._lock:
            token_row = self.store._connection.execute(
                "SELECT user_key, expires_at_us FROM line_web_short_tokens"
            ).fetchone()
        self.assertEqual(token_row["user_key"], "telegram:777")
        self.assertEqual(
            token_row["expires_at_us"],
            int((NOW + timedelta(minutes=30)).timestamp() * 1_000_000),
        )
        self.assertEqual(len(self.telegram.reply_requests), 1)
        welcome = self.telegram.reply_requests[0][1][0]
        self.assertIsInstance(welcome, StatusMessage)
        markup = welcome.reply_markup
        self.assertIsNotNone(markup)
        button = markup["inline_keyboard"][0][0]  # type: ignore[index]
        self.assertEqual(button["text"], "開啟設定")
        self.assertTrue(
            button["url"].startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        short_token = button["url"].split("#token=", 1)[1]
        exchanged = await self._exchange(short_token)
        self.assertEqual(exchanged.status_code, 200)
        long_token = exchanged.json()["token"]
        loaded = await self.client.get(
            "/api/line-web/settings",
            headers={"Authorization": f"Bearer {long_token}"},
        )
        self.assertEqual(loaded.status_code, 200)
        self.assertEqual((await self._exchange(short_token)).status_code, 401)

        # /result ACK/status does not attach buttons or mint short tokens.
        tokens_before = self._short_token_count()
        await self.service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="message",
                text="/result",
            )
        )
        self.assertEqual(self._short_token_count(), tokens_before)
        result_message = self.telegram.reply_requests[-1][1][0]
        self.assertIsInstance(result_message, StatusMessage)
        self.assertIsNone(result_message.reply_markup)
