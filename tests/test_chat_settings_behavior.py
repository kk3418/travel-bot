from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from tests.helpers import (
    NOW,
    FakeFlightProvider,
    FakeLineClient,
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
from travelbot.bot.rich_menu import build_rich_menu_payload
from travelbot.bot.telegram import HttpTelegramClient
from travelbot.models import UserSearchSettings


class ChatSettingsRecoveryBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = make_settings(self.root, telegram_bot_token="")
        self.line = FakeLineClient()
        self.telegram_sent: list[dict] = []

        def telegram_handler(request: httpx.Request) -> httpx.Response:
            self.telegram_sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": True})

        holder: dict[str, object] = {}
        telegram = HttpTelegramClient(
            "123:test-token",
            transport=httpx.MockTransport(telegram_handler),
            settings_url_factory=lambda chat_id: holder["service"].telegram_settings_url(chat_id),  # type: ignore[union-attr]
        )
        self.telegram = telegram
        app = create_app(
            self.settings,
            provider=FakeFlightProvider(),
            transport=TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: telegram}
            ),
            start_scheduler=False,
            clock=lambda: NOW,
            provision_line_menu=False,
        )
        self.app = app
        self.service = app.state.service
        holder["service"] = self.service
        self.store = app.state.store
        self.server, self.server_task, port = await launch_uvicorn(app)
        self.base_url = f"http://127.0.0.1:{port}"
        self.client = httpx.AsyncClient(
            base_url=self.base_url, timeout=5.0
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.server.should_exit = True  # type: ignore[attr-defined]
        await asyncio.wait_for(self.server_task, timeout=5)
        await self.service.transport.close()
        self.temp_dir.cleanup()

    async def _exchange_and_load(
        self, short_token: str, *, bearer_assert: str = ""
    ) -> dict:
        exchanged = await self.client.post(
            "/api/line-web/token/exchange",
            json={"token": short_token},
        )
        self.assertEqual(exchanged.status_code, 200)
        long_token = exchanged.json()["token"]
        loaded = await self.client.get(
            "/api/line-web/settings",
            headers={"Authorization": f"Bearer {long_token}"},
        )
        self.assertEqual(loaded.status_code, 200)
        return loaded.json()

    async def test_line_rich_menu_help_action_recovers_expired_session(self) -> None:
        payload = build_rich_menu_payload()
        self.assertEqual(
            [
                area["action"]["text"]  # type: ignore[index]
                for area in payload["areas"]  # type: ignore[union-attr]
            ],
            ["/result", "/help"],
        )
        help_text = payload["areas"][1]["action"]["text"]  # type: ignore[index]
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "evt-behavior-help",
                        "replyToken": "rt-behavior-help",
                        "source": {"type": "user", "userId": "U-journey"},
                        "message": {"id": "m-behavior-help", "type": "text", "text": help_text},
                    }
                ]
            }
        ).encode("utf-8")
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
        help_message = self.line.replies[0][1]
        self.assertTrue(
            help_message.line_help_uri.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        short_token = help_message.line_help_uri.split("#token=", 1)[1]
        loaded = await self._exchange_and_load(short_token)
        self.assertEqual(loaded["origin"], self.settings.origin)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-journey"),
            UserSearchSettings(),
        )

    async def test_telegram_message_button_recovers_expired_session(self) -> None:
        with self.store._lock:
            before = int(
                self.store._connection.execute(
                    "SELECT COUNT(*) FROM line_web_short_tokens"
                ).fetchone()[0]
            )
        self.assertEqual(before, 0)
        await self.service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="welcome",
            )
        )
        self.assertEqual(len(self.telegram_sent), 1)
        payload = self.telegram_sent[0]
        self.assertEqual(payload["chat_id"], "777")
        button = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "開啟設定")
        self.assertTrue(
            button["url"].startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        short_token = button["url"].split("#token=", 1)[1]
        loaded = await self._exchange_and_load(short_token)
        self.assertEqual(loaded["origin"], self.settings.origin)

        exchanged = await self.client.post(
            "/api/line-web/token/exchange",
            json={"token": short_token},
        )
        self.assertEqual(exchanged.status_code, 401)
        # A second message mints a fresh usable token at send time.
        await self.service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="welcome",
            )
        )
        self.assertEqual(len(self.telegram_sent), 2)
        second_url = self.telegram_sent[1]["reply_markup"]["inline_keyboard"][0][0]["url"]
        self.assertNotEqual(second_url, button["url"])
        second_token = second_url.split("#token=", 1)[1]
        exchanged2 = await self.client.post(
            "/api/line-web/token/exchange",
            json={"token": second_token},
        )
        self.assertEqual(exchanged2.status_code, 200)
        long_token = exchanged2.json()["token"]
        updated = await self.client.put(
            "/api/line-web/settings",
            headers={"Authorization": f"Bearer {long_token}"},
            json={
                "destination": "kix",
                "date_start": "2027-02-08",
                "date_end": "2027-02-13",
                "airlines": None,
                "max_stops": None,
                "source": "skyscanner",
                "result_limit": 5,
                "notify": {"enabled": False, "time": None},
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:777").destination,
            "KIX",
        )
