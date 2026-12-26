"""Real-socket smoke test for the LINE settings web flow.

The detailed unit/API matrices live in test_web_api.py, test_web_auth.py,
test_line.py, test_service.py and test_telegram.py. This smoke starts a real
uvicorn socket with a real SQLite file and fake transport/provider, obtains
the settings link from the signed LINE /help webhook, exchanges the short
token, edits settings, queries, and verifies persistence after a restart.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import uvicorn

from tests.helpers import (
    FakeLineClient,
    FakeTelegramClient,
    make_date_result,
    make_offer,
    make_settings,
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
from travelbot.bot.line import verify_signature
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.store import NotificationStore
from travelbot.web_auth import hash_token


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


class SearchSettingsProvider:
    configured = True

    def __init__(self) -> None:
        self.plans = []

    async def search(self, criteria, *, now, max_stops: int = 0):
        self.plans.append(criteria)
        code = criteria.airlines[0] if criteria.airlines else "IT"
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
                        booking_url=(
                            "https://www.google.com/travel/flights/search"
                            "?tfs=web-smoke"
                        ),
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
        self.settings = make_settings(self.root)
        self.servers: list[tuple[httpx.AsyncClient, uvicorn.Server, asyncio.Task]] = []
        self.line = FakeLineClient()
        self.provider = SearchSettingsProvider()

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
        line: FakeLineClient,
        provider,
        telegram: FakeTelegramClient | None = None,
    ):
        store = NotificationStore(self.settings.state_path)
        telegram_client = telegram if telegram is not None else FakeTelegramClient()
        router = TransportRouter(
            {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram_client}
        )
        app = create_app(
            self.settings,
            provider=provider,  # type: ignore[arg-type]
            transport=router,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
        self.servers.append((client, server, task))
        return app, client

    def _signed_event(
        self,
        *,
        event_type: str = "message",
        event_id: str,
        user_id: str,
        text: str = "",
    ) -> tuple[bytes, dict[str, str]]:
        if event_type == "message":
            event = {
                "type": "message",
                "webhookEventId": event_id,
                "replyToken": f"{event_id}-reply",
                "source": {"type": "user", "userId": user_id},
                "message": {"id": event_id, "type": "text", "text": text},
            }
        else:
            event = {
                "type": "follow",
                "webhookEventId": event_id,
                "replyToken": f"{event_id}-reply",
                "source": {"type": "user", "userId": user_id},
                "follow": {"isUnblocked": False},
            }
        body = json.dumps({"events": [event]}, ensure_ascii=False).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                self.settings.line_channel_secret.encode("utf-8"),
                body,
                hashlib.sha256,
            ).digest()
        ).decode()
        return body, {
            "x-line-signature": signature,
            "content-type": "application/json",
        }

    async def test_web_settings_flow_real_http_help_exchange_query_and_restart(
        self,
    ) -> None:
        app, client = await self._launch(
            line=self.line, provider=self.provider
        )
        body, headers = self._signed_event(
            event_id="help-1", user_id="U-a", text="/help"
        )
        response = await client.post("/webhook", content=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(self.line.reply_event.wait(), timeout=2)
        help_message = self.line.reply_requests[-1][1][0]
        self.assertTrue(
            help_message.line_help_uri.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        short = help_message.line_help_uri.split("#token=", 1)[1]

        # Static page is public; settings require the exchanged long token.
        page = await client.get("/line/settings")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertIn('id="limitAirlinesCheckbox"', page.text)
        self.assertIn('id="airlineFilterSection" hidden', page.text)
        self.assertIn("僅限特定航空", page.text)
        unauthorized = await client.get("/api/line-web/settings")
        self.assertEqual(unauthorized.status_code, 401)

        exchanged = await client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(exchanged.status_code, 200)
        self.assertEqual(
            exchanged.json()["expires_at"],
            (NOW + timedelta(days=1)).isoformat(),
        )
        long_token = exchanged.json()["token"]
        auth = {"Authorization": f"Bearer {long_token}"}
        reused = await client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(reused.status_code, 401)

        settings = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(settings.status_code, 200)
        self.assertEqual(settings.json()["destination"], "FUK")
        self.assertIsNone(settings.json()["airlines"])
        self.assertIn("FUK", [a["code"] for a in settings.json()["airports"]])

        invalid = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": "kix",
                "date_start": "2027-02-08",
                "date_end": "2027-02-14",
                "airlines": ["ci", "br"],
                "notify": {"enabled": True, "time": "9:00"},
            },
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()["field"], "time")
        unchanged = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(unchanged.json()["destination"], "FUK")
        self.assertEqual(
            unchanged.json()["notify"], {"enabled": False, "time": None}
        )

        applied = await client.put(
            "/api/line-web/settings",
            headers=auth,
            json={
                "destination": "kix",
                "date_start": "2027-02-08",
                "date_end": "2027-02-14",
                "airlines": ["ci", "br"],
                "notify": {"enabled": True, "time": "10:30"},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["destination"], "KIX")
        self.assertEqual(applied.json()["airlines"], ["BR", "CI"])
        self.assertEqual(
            applied.json()["notify"], {"enabled": True, "time": "10:30"}
        )

        # Telegram user shares the same page API with a telegram:<chat id> token.
        telegram_url = app.state.service.telegram_settings_url("777")
        self.assertTrue(
            telegram_url.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        tg_short = telegram_url.split("#token=", 1)[1]
        tg_exchange = await client.post(
            "/api/line-web/token/exchange", json={"token": tg_short}
        )
        self.assertEqual(tg_exchange.status_code, 200)
        tg_token = tg_exchange.json()["token"]
        tg_auth = {"Authorization": f"Bearer {tg_token}"}
        tg_before = await client.get("/api/line-web/settings", headers=tg_auth)
        self.assertEqual(tg_before.status_code, 200)
        self.assertEqual(tg_before.json()["destination"], "FUK")
        tg_applied = await client.put(
            "/api/line-web/settings",
            headers=tg_auth,
            json={
                "destination": "NRT",
                "date_start": "2027-03-01",
                "date_end": "2027-03-09",
                "airlines": ["jl"],
                "notify": {"enabled": False},
            },
        )
        self.assertEqual(tg_applied.status_code, 200, tg_applied.text)
        line_still = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(line_still.json()["destination"], "KIX")
        self.assertEqual(line_still.json()["notify"]["enabled"], True)

        query = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(query.status_code, 200)
        self.assertEqual(query.json()["status"], "results")
        self.assertEqual(len(self.provider.plans), 1)
        plan = self.provider.plans[0]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.date_start, date(2027, 2, 8))
        self.assertEqual(plan.date_end, date(2027, 2, 14))
        self.assertEqual(plan.airlines, ("BR", "CI"))
        self.assertEqual(self.line.push_requests, [])
        cached = await client.post("/api/line-web/query", headers=auth)
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(len(self.provider.plans), 1)

        # Old slash commands through the signed webhook are pure no-ops.
        replies_before = len(self.line.reply_requests)
        for event_id, text in (
            ("old-dest", "/destination NRT"),
            ("old-notify", "/notify off"),
            ("old-reset", "/reset"),
        ):
            old_body, old_headers = self._signed_event(
                event_id=event_id, user_id="U-a", text=text
            )
            old_response = await client.post(
                "/webhook", content=old_body, headers=old_headers
            )
            self.assertEqual(old_response.status_code, 200)
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.line.reply_requests), replies_before)
        unchanged = await client.get("/api/line-web/settings", headers=auth)
        self.assertEqual(unchanged.json()["destination"], "KIX")
        self.assertEqual(unchanged.json()["notify"]["enabled"], True)

        # Restart the real server/store; the long token and settings persist.
        first_client, first_server, first_task = self.servers.pop()
        await first_client.aclose()
        first_server.should_exit = True
        await first_task

        line2 = FakeLineClient()
        provider2 = SearchSettingsProvider()
        app2, client2 = await self._launch(line=line2, provider=provider2)
        persisted = await client2.get("/api/line-web/settings", headers=auth)
        self.assertEqual(persisted.status_code, 200)
        data = persisted.json()
        self.assertEqual(data["destination"], "KIX")
        self.assertEqual(data["date_start"], "2027-02-08")
        self.assertEqual(data["date_end"], "2027-02-14")
        self.assertEqual(data["airlines"], ["BR", "CI"])
        self.assertEqual(data["notify"], {"enabled": True, "time": "10:30"})
        self.assertEqual(
            app2.state.store.get_notify_setting("line:U-a").start_date,
            NOW.date(),
        )

        tg_persisted = await client2.get(
            "/api/line-web/settings", headers=tg_auth
        )
        self.assertEqual(tg_persisted.status_code, 200)
        self.assertEqual(tg_persisted.json()["destination"], "NRT")
        self.assertEqual(tg_persisted.json()["date_start"], "2027-03-01")
        self.assertEqual(tg_persisted.json()["airlines"], ["JL"])

        # The settings page no longer calls reset, but the legacy endpoint is
        # still authenticated and isolated per user.
        reset = await client2.post("/api/line-web/reset", headers=auth)
        self.assertEqual(reset.status_code, 200)
        self.assertEqual(reset.json()["destination"], "FUK")
        self.assertEqual(reset.json()["notify"], {"enabled": False, "time": None})
        self.assertEqual(
            app2.state.store.get_user_search_settings("line:U-a").destination,
            None,
        )
        tg_after_line_reset = await client2.get(
            "/api/line-web/settings", headers=tg_auth
        )
        self.assertEqual(tg_after_line_reset.json()["destination"], "NRT")
        self.assertEqual(verify_signature(b"{}", "", "secret"), False)


    async def test_AC10_AC11_AC12_real_http_telegram_entry_removed_commands_and_old_tokens(
        self,
    ) -> None:
        telegram = FakeTelegramClient()
        app, client = await self._launch(
            line=self.line, provider=self.provider, telegram=telegram
        )
        # Existing long tokens are shortened to created_at + 24h on read.
        store = app.state.store
        old_created = NOW - timedelta(hours=25)
        store.create_web_long_token(
            hash_token("old-7d-real-token"),
            "line:U-old",
            old_created + timedelta(days=7),
            old_created,
        )
        old = await client.get(
            "/api/line-web/settings",
            headers={"Authorization": "Bearer old-7d-real-token"},
        )
        self.assertEqual(old.status_code, 401)
        recent_created = NOW - timedelta(hours=2)
        store.create_web_long_token(
            hash_token("recent-7d-real-token"),
            "line:U-recent",
            recent_created + timedelta(days=7),
            recent_created,
        )
        recent = await client.get(
            "/api/line-web/settings",
            headers={"Authorization": "Bearer recent-7d-real-token"},
        )
        self.assertEqual(recent.status_code, 200)

        service = app.state.service

        # Removed Telegram commands and old inline callbacks are silent.
        for text in (
            "/notify 09:00",
            "/destination KIX",
            "/dates 2027-02-08 2027-02-15",
            "/airlines toggle CI",
            "/reset",
            "/notify@mybot off",
            "2027-02-08",
        ):
            await service.handle_inbound(
                InboundEvent(
                    recipient=Recipient(TELEGRAM_CHANNEL, "456"),
                    target=ReplyTarget("456", channel=TELEGRAM_CHANNEL),
                    kind="message",
                    text=text,
                )
            )
        self.assertEqual(telegram.replies, [])
        self.assertEqual(telegram.pushes, [])
        self.assertNotIn(("telegram", "456"), store.list_recipients())
        self.assertEqual(self.provider.plans, [])

        await service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "456"),
                target=ReplyTarget("456", channel=TELEGRAM_CHANNEL),
                kind="callback",
                callback_query_id="cb-old",
                callback_message_id=50,
                callback_data="tgd:d:2027-02-08",
            )
        )
        self.assertEqual(telegram.callback_answers, ["cb-old"])
        self.assertEqual(telegram.replies, [])
        self.assertNotIn(("telegram", "456"), store.list_recipients())

        # Telegram /start opens the shared page with a fresh token.
        await service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="welcome",
            )
        )
        welcome = telegram.replies[-1][1]
        self.assertIsInstance(welcome, StatusMessage)
        assert isinstance(welcome, StatusMessage)
        self.assertIn("/result", welcome.text)
        button = welcome.reply_markup["inline_keyboard"][0][0]  # type: ignore[index]
        self.assertEqual(button["text"], "開啟設定")
        self.assertTrue(
            button["url"].startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        short = button["url"].split("#token=", 1)[1]
        exchanged = await client.post(
            "/api/line-web/token/exchange", json={"token": short}
        )
        self.assertEqual(exchanged.status_code, 200)
        self.assertEqual(
            exchanged.json()["expires_at"],
            (NOW + timedelta(days=1)).isoformat(),
        )
        tg_auth = {"Authorization": f"Bearer {exchanged.json()['token']}"}
        tg_page = await client.get("/api/line-web/settings", headers=tg_auth)
        self.assertEqual(tg_page.status_code, 200)
        self.assertEqual(tg_page.json()["destination"], "FUK")

        applied = await client.put(
            "/api/line-web/settings",
            headers=tg_auth,
            json={
                "destination": "KIX",
                "date_start": "2027-02-08",
                "date_end": "2027-02-15",
                "airlines": ["JL", "BR"],
                "notify": {"enabled": False, "time": "bad"},
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["destination"], "KIX")
        self.assertEqual(applied.json()["airlines"], ["BR", "JL"])
        self.assertEqual(
            applied.json()["notify"], {"enabled": False, "time": None}
        )
        self.assertNotIn(("line", "777"), store.list_recipients())

        query = await client.post("/api/line-web/query", headers=tg_auth)
        self.assertEqual(query.status_code, 200)
        self.assertEqual(query.json()["status"], "results")
        self.assertEqual(self.provider.plans[-1].destination, "KIX")
        self.assertEqual(self.provider.plans[-1].date_start, date(2027, 2, 8))
        self.assertEqual(self.provider.plans[-1].date_end, date(2027, 2, 15))
        self.assertEqual(self.provider.plans[-1].airlines, ("BR", "JL"))
        self.assertEqual(self.line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])

        # After applying KIX, Telegram /start shows the saved personal route.
        await service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="welcome",
            )
        )
        welcome_after_apply = telegram.replies[-1][1]
        self.assertIsInstance(welcome_after_apply, StatusMessage)
        self.assertIn("目前航線：TPE ⇄ KIX", welcome_after_apply.text)
        self.assertNotIn("TPE ⇄ FUK", welcome_after_apply.text)
        self.assertNotIn("/help", welcome_after_apply.text)
        self.assertIn("/result", welcome_after_apply.text)

        # /result uses the same saved settings and the day's cache.
        await service.handle_inbound(
            InboundEvent(
                recipient=Recipient(TELEGRAM_CHANNEL, "777"),
                target=ReplyTarget("777", channel=TELEGRAM_CHANNEL),
                kind="message",
                text="/result",
            )
        )
        result_reply = telegram.replies[-1][1]
        self.assertIsInstance(result_reply, CarouselMessage)
        self.assertEqual(self.provider.plans[-1].destination, "KIX")
        self.assertEqual(len(self.line.push_requests), 0)
        self.assertEqual(len(telegram.push_requests), 0)

        replies_before = len(telegram.replies)
        pushes_before = len(telegram.push_requests)
        plans_before = len(self.provider.plans)
        for text in ("/help", "/help extra", "/help@mybot", "/query"):
            await service.handle_inbound(
                InboundEvent(
                    recipient=Recipient(TELEGRAM_CHANNEL, "888"),
                    target=ReplyTarget("888", channel=TELEGRAM_CHANNEL),
                    kind="message",
                    text=text,
                )
            )
        self.assertEqual(len(telegram.replies), replies_before)
        self.assertEqual(len(telegram.push_requests), pushes_before)
        self.assertEqual(len(self.provider.plans), plans_before)
        self.assertNotIn(("telegram", "888"), store.list_recipients())
        self.assertIn(("telegram", "777"), store.list_recipients())


if __name__ == "__main__":
    unittest.main()
