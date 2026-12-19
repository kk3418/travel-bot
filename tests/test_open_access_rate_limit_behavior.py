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
    make_date_result,
    make_offer,
    message_text_content,
)
from travelbot.api import create_app
from travelbot.bot.base import (
    LINE_CHANNEL,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.bot.message import CarouselMessage
from travelbot.bot.telegram import normalize_update
from travelbot.config import load_settings
from travelbot.models import UserSearchSettings
from travelbot.service import (
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    TravelBotService,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
TOKEN = "behavior-query-token-0123456789abcdef"
QUERY_PATH = "/explore-flights-price"
BASE_CONFIG = {
    "timezone": "Asia/Taipei",
    "schedule": {"daily_at": "09:00"},
    "origin": "TPE",
    "destination": "FUK",
    "trip_days": 6,
    "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
    "daily_search_limit": 10,
    "state_file": "data/travelbot.sqlite3",
}


class BehaviorProvider:
    configured = True

    def __init__(self) -> None:
        self.plans = []

    async def search(self, plan, *, now):
        self.plans.append(plan)
        return tuple(
            make_date_result(
                departure_date,
                return_date=plan.return_date(departure_date),
                offers=(
                    make_offer(
                        origin=plan.origin,
                        destination=plan.destination,
                        departure_date=departure_date,
                        return_date=plan.return_date(departure_date),
                    ),
                ),
            )
            for departure_date in plan.departure_dates
        )


def write_config(root: Path, **overrides: object) -> Path:
    config = dict(BASE_CONFIG)
    config.update(overrides)
    path = root / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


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


async def _stop_server(server, task) -> None:
    server.should_exit = True
    await task


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("Timed out waiting for behavior condition.")
        await asyncio.sleep(0)


class OpenAccessRateLimitBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def _post_line_events(self, client, settings, events) -> int:
        body = json.dumps({"events": events}, ensure_ascii=False).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                settings.line_channel_secret.encode("utf-8"),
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

    def _message_event(
        self,
        event_id: str,
        user_id: str,
        text: str,
        *,
        source_type: str = "user",
        extra_source: dict | None = None,
    ) -> dict:
        source: dict[str, object] = {"type": source_type}
        if source_type == "user":
            source["userId"] = user_id
        elif source_type == "group":
            source["groupId"] = "G-1"
            if user_id:
                source["userId"] = user_id
        if extra_source:
            source.update(extra_source)
        return {
            "type": "message",
            "webhookEventId": event_id,
            "replyToken": f"{event_id}-reply",
            "source": source,
            "message": {"id": event_id, "type": "text", "text": text},
        }

    async def test_AC1_AC3_AC4_AC5_real_http_open_access_registry_import_unfollow(
        self,
    ) -> None:
        config_path = write_config(self.root)
        settings = load_settings(
            config_path,
            environ={
                "LINE_ALLOWED_USER_IDS": "U-legacy",
                "TELEGRAM_ALLOWED_CHAT_IDS": "555",
                "LINE_CHANNEL_SECRET": "channel-secret",
            },
        )
        provider = BehaviorProvider()
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                # A brand-new user can follow (welcome + registration).
                line.reply_event.clear()
                follow = {
                    "type": "follow",
                    "webhookEventId": "follow-new",
                    "replyToken": "follow-new-reply",
                    "source": {"type": "user", "userId": "U-new"},
                    "follow": {"isUnblocked": False},
                }
                self.assertEqual(
                    await self._post_line_events(client, settings, [follow]), 200
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn("歡迎", line.reply_requests[-1][1][0].text)
                self.assertIn(
                    "line:U-new",
                    [f"{c}:{u}" for c, u in app.state.store.list_recipients()],
                    "follow should register the user",
                )

                # A non-legacy user can change settings and query.
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [
                        self._message_event(
                            "dest-new", "U-new", "/destination kix"
                        )
                    ],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn("KIX", line.reply_requests[-1][1][0].text)
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-new").destination,
                    "KIX",
                )

                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("query-second", "U-second", "/query")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertEqual(
                    line.reply_requests[-1][1][0].text,
                    "查詢中，完成後會再傳送結果。",
                )
                await asyncio.wait_for(line.push_event.wait(), timeout=2)
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(
                    app.state.store.list_recipients(),
                    (
                        ("line", "U-legacy"),
                        ("telegram", "555"),
                        ("line", "U-new"),
                        ("line", "U-second"),
                    ),
                )

                # Group source is ignored (even when sent before a valid event).
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [
                        self._message_event(
                            "group-ignored",
                            "U-group",
                            "/query",
                            source_type="group",
                        ),
                        self._message_event("follow-check", "U-check", "/help"),
                    ],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertNotIn(
                    ("line", "U-group"), app.state.store.list_recipients()
                )
                self.assertIn(
                    ("line", "U-check"), app.state.store.list_recipients()
                )

                # Unfollow silently removes the registry row, keeps settings.
                recipients_before = len(app.state.store.list_recipients())
                unfollow = {
                    "type": "unfollow",
                    "webhookEventId": "unfollow-new",
                    "source": {"type": "user", "userId": "U-new"},
                }
                self.assertEqual(
                    await self._post_line_events(client, settings, [unfollow]),
                    200,
                )
                await _wait_until(
                    lambda: ("line", "U-new")
                    not in app.state.store.list_recipients()
                )
                self.assertEqual(
                    len(app.state.store.list_recipients()), recipients_before - 1
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-new").destination,
                    "KIX",
                )

                # Re-follow re-registers at the end of the registry.
                line.reply_event.clear()
                refollow = {
                    **follow,
                    "webhookEventId": "follow-new-2",
                    "replyToken": "follow-new-2-reply",
                }
                await self._post_line_events(client, settings, [refollow])
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertEqual(
                    app.state.store.list_recipients()[-1], ("line", "U-new")
                )
        finally:
            await _stop_server(server, task)

        # Reopen the same SQLite file: registry and settings persist.
        persisted = NotificationStore(settings.state_path)
        try:
            self.assertEqual(
                persisted.list_recipients(),
                (
                    ("line", "U-legacy"),
                    ("telegram", "555"),
                    ("line", "U-second"),
                    ("line", "U-check"),
                    ("line", "U-new"),
                ),
            )
            self.assertEqual(
                persisted.get_user_search_settings("line:U-new").destination, "KIX"
            )
        finally:
            persisted.close()

        # Restarting with a different legacy env must not re-import.
        settings2 = load_settings(
            config_path,
            environ={
                "LINE_ALLOWED_USER_IDS": "U-late",
                "TELEGRAM_ALLOWED_CHAT_IDS": "999",
            },
        )
        app2 = create_app(
            settings2,
            provider=BehaviorProvider(),
            transport=FakeLineClient(),
            start_scheduler=False,
            clock=lambda: NOW,
        )
        try:
            self.assertNotIn(
                ("line", "U-late"), app2.state.store.list_recipients()
            )
            self.assertNotIn(
                ("telegram", "999"), app2.state.store.list_recipients()
            )
        finally:
            app2.state.store.close()

    async def test_AC14_real_http_postback_registration_and_pending_flow(
        self,
    ) -> None:
        config_path = write_config(self.root)
        settings = load_settings(
            config_path,
            environ={"LINE_CHANNEL_SECRET": "channel-secret"},
        )
        provider = BehaviorProvider()
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as client:
                # Non-legacy user starts the /dates pending flow.
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("dates-start", "U-post", "/dates")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn(
                    ("line", "U-post"), app.state.store.list_recipients()
                )

                start_postback = {
                    "type": "postback",
                    "webhookEventId": "pb-start-behavior",
                    "replyToken": "pb-start-behavior-reply",
                    "source": {"type": "user", "userId": "U-post"},
                    "postback": {
                        "data": "line_settings:dates_start",
                        "params": {"date": "2027-02-08"},
                    },
                }
                line.reply_event.clear()
                await self._post_line_events(
                    client, settings, [start_postback]
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                end_prompt = line.reply_requests[-1][1][0]
                self.assertIn("2027-02-08", end_prompt.text)

                end_postback = {
                    "type": "postback",
                    "webhookEventId": "pb-end-behavior",
                    "replyToken": "pb-end-behavior-reply",
                    "source": {"type": "user", "userId": "U-post"},
                    "postback": {
                        "data": "line_settings:dates_end",
                        "params": {"date": "2027-02-21"},
                    },
                }
                line.reply_event.clear()
                await self._post_line_events(
                    client, settings, [end_postback]
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                saved = app.state.store.get_user_search_settings("line:U-post")
                self.assertEqual(
                    (saved.date_start, saved.date_end),
                    (date(2027, 2, 8), date(2027, 2, 21)),
                )

                # Invalid postbacks do not register or reply. A trailing valid
                # event flushes the task ordering before checking recipients.
                invalid = {
                    **start_postback,
                    "webhookEventId": "pb-invalid-behavior",
                    "replyToken": "pb-invalid-behavior-reply",
                    "source": {"type": "user", "userId": "U-bad"},
                    "postback": {
                        "data": "line_settings:dates_start",
                        "params": {"date": "2027-02-30"},
                    },
                }
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [
                        invalid,
                        self._message_event("flush-after", "U-after", "/help"),
                    ],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                recipients = [
                    f"{channel}:{user_id}"
                    for channel, user_id in app.state.store.list_recipients()
                ]
                self.assertNotIn("line:U-bad", recipients)
                self.assertIn("line:U-after", recipients)
        finally:
            await _stop_server(server, task)

    async def test_AC6_AC7_AC8_AC9_AC10_real_http_rate_limit_cache_http_and_push(
        self,
    ) -> None:
        config_path = write_config(
            self.root,
            rate_limit={"max_queries": 2, "window_minutes": 60},
            daily_search_limit=10,
        )
        settings = load_settings(
            config_path,
            environ={
                "LINE_ALLOWED_USER_IDS": "U-a",
                "HTTP_QUERY_TOKEN": TOKEN,
                "LINE_CHANNEL_SECRET": "channel-secret",
            },
        )
        provider = BehaviorProvider()
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as client:
                # Search 1: chat /query from the legacy user (FUK).
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-a", "U-a", "/query")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                await asyncio.wait_for(line.push_event.wait(), timeout=2)
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(app.state.store.search_count(NOW.date()), 1)
                self.assertEqual(
                    app.state.store.recent_search_count(NOW, 60), 1
                )

                # Search 2: HTTP query with another destination.
                headers = {"Authorization": f"Bearer {TOKEN}"}
                second = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={"destination": "kix", "trip_days": "6"},
                )
                self.assertEqual(second.status_code, 200)
                self.assertEqual(second.json()["status"], "results")
                self.assertEqual(len(provider.plans), 2)
                self.assertEqual(app.state.store.search_count(NOW.date()), 2)
                self.assertEqual(
                    app.state.store.recent_search_count(NOW, 60), 2
                )

                # HTTP short-window limit returns 429 without provider/quota.
                limited = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={"destination": "nrt", "trip_days": "6"},
                )
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(
                    limited.json(),
                    {
                        "error": "rate_limited",
                        "message": RATE_LIMITED_MESSAGE,
                    },
                )
                self.assertEqual(len(provider.plans), 2)
                self.assertEqual(app.state.store.search_count(NOW.date()), 2)

                # Cache hit still succeeds over HTTP while rate-limited.
                cached_http = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={"destination": "KIX", "trip_days": "6"},
                )
                self.assertEqual(cached_http.status_code, 200)
                self.assertEqual(cached_http.json()["status"], "results")
                self.assertEqual(len(provider.plans), 2)

                # Setting command from a new user is accepted and registers
                # them, then their uncached /query gets a direct rate reply
                # (no ACK, no push).
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [
                        self._message_event(
                            "dest-c", "U-c", "/destination nrt"
                        )
                    ],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-c", "U-c", "/query")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertEqual(
                    line.reply_requests[-1][1][0].text, RATE_LIMITED_MESSAGE
                )
                # No push request for the rate-limited direct reply.
                self.assertEqual(len(line.push_requests), 1)
                self.assertEqual(len(line.pushes), 1)
                self.assertEqual(len(provider.plans), 2)
                self.assertEqual(app.state.store.search_count(NOW.date()), 2)

                # Chat cache hit (U-a default FUK) still replies with carousel.
                line.reply_event.clear()
                push_requests_before = len(line.push_requests)
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-a-cache", "U-a", "/query")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIsInstance(
                    line.reply_requests[-1][1][0], CarouselMessage
                )
                self.assertEqual(
                    len(line.push_requests), push_requests_before
                )

                # Settings commands keep working while rate-limited.
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("days-c", "U-c", "/days 8")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn("8 天", line.reply_requests[-1][1][0].text)
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-c").trip_days,
                    8,
                )

                # Daily push is not blocked by the short limit but still
                # records a provider search event. U-a and U-b have cached
                # groups (U-b is not registered yet? use U-c's uncached NRT).
                result = await app.state.service.run_daily_search(NOW)
                self.assertIn(result.status, {"notified", "notified_partial"})
                self.assertEqual(len(provider.plans), 3)
                self.assertEqual(app.state.store.search_count(NOW.date()), 3)
                self.assertEqual(
                    app.state.store.recent_search_count(NOW, 60), 3
                )
                # U-a received the LINE daily push for its cached FUK group
                # and U-c's NRT group was searched and pushed.
                self.assertTrue(
                    any(
                        recipient == "U-c"
                        for recipient, _ in line.push_requests
                    )
                )
        finally:
            await _stop_server(server, task)

    async def test_AC7_AC8_AC9_quota_precedence_and_restart_persistence(
        self,
    ) -> None:
        config_path = write_config(
            self.root,
            rate_limit={"max_queries": 1, "window_minutes": 60},
            daily_search_limit=1,
        )
        settings = load_settings(
            config_path,
            environ={
                "LINE_ALLOWED_USER_IDS": "U-a",
                "HTTP_QUERY_TOKEN": TOKEN,
                "LINE_CHANNEL_SECRET": "channel-secret",
            },
        )
        provider = BehaviorProvider()
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        try:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as client:
                first = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={"destination": "kix", "trip_days": "6"},
                )
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first.json()["status"], "results")

                # Daily quota and short limit are both full: quota wins.
                exhausted = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={"destination": "nrt", "trip_days": "6"},
                )
                self.assertEqual(exhausted.status_code, 200)
                self.assertEqual(
                    exhausted.json()["status"], "quota_exhausted"
                )
                self.assertEqual(
                    exhausted.json()["message"], QUOTA_EXHAUSTED_MESSAGE
                )

                # Chat precheck also prefers the daily quota message.
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-b", "U-b", "/query")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertEqual(
                    line.reply_requests[-1][1][0].text,
                    QUOTA_EXHAUSTED_MESSAGE,
                )
        finally:
            await _stop_server(server, task)

        # Restart against the same SQLite file with daily quota raised:
        # the persisted short-window event still rate-limits a fresh query.
        write_config(
            self.root,
            rate_limit={"max_queries": 1, "window_minutes": 60},
            daily_search_limit=5,
        )
        settings2 = load_settings(
            config_path,
            environ={
                "HTTP_QUERY_TOKEN": TOKEN,
                "LINE_CHANNEL_SECRET": "channel-secret",
            },
        )
        app2 = create_app(
            settings2,
            provider=BehaviorProvider(),
            transport=FakeLineClient(),
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server2, task2, port2 = await _start_server(app2)
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port2}"
            ) as client:
                limited = await client.get(
                    QUERY_PATH,
                    headers={"Authorization": f"Bearer {TOKEN}"},
                    params={"destination": "bkk", "trip_days": "6"},
                )
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(
                    limited.json()["error"], "rate_limited"
                )
                self.assertEqual(
                    app2.state.store.search_count(NOW.date()), 1
                )
                # Existing recipient registry persists; no duplicate import.
                self.assertIn(
                    ("line", "U-a"), app2.state.store.list_recipients()
                )
                self.assertNotIn(
                    ("line", "U-late"), app2.state.store.list_recipients()
                )
        finally:
            await _stop_server(server2, task2)

    async def test_AC2_AC3_telegram_private_registration_with_real_sqlite(
        self,
    ) -> None:
        config_path = write_config(self.root)
        settings = load_settings(
            config_path,
            environ={"TELEGRAM_BOT_TOKEN": "test-token"},
        )
        store = NotificationStore(settings.state_path)
        provider = BehaviorProvider()
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter(
                {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
            ),
            store,
            clock=lambda: NOW,
        )
        try:
            private_start = normalize_update(
                {
                    "update_id": 1,
                    "message": {
                        "chat": {"id": 123, "type": "private"},
                        "text": "/start",
                    },
                },
                settings,
            )
            group_update = normalize_update(
                {
                    "update_id": 2,
                    "message": {
                        "chat": {"id": 123, "type": "group"},
                        "text": "/query",
                    },
                },
                settings,
            )
            self.assertIsNotNone(private_start)
            self.assertIsNone(group_update)
            assert private_start is not None
            await service.handle_inbound(private_start)
            self.assertIn("歡迎", telegram.replies[-1][1].text)

            private_message = normalize_update(
                {
                    "update_id": 3,
                    "message": {
                        "chat": {"id": 456, "type": "private"},
                        "text": "/destination kix",
                    },
                },
                settings,
            )
            assert private_message is not None
            await service.handle_inbound(private_message)
            self.assertEqual(
                store.get_user_search_settings("telegram:456").destination,
                "KIX",
            )
            self.assertEqual(
                store.list_recipients(),
                (("telegram", "123"), ("telegram", "456")),
            )
            self.assertEqual(provider.plans, [])
        finally:
            store.close()

        reopened = NotificationStore(settings.state_path)
        try:
            self.assertEqual(
                reopened.list_recipients(),
                (("telegram", "123"), ("telegram", "456")),
            )
            self.assertEqual(
                reopened.get_user_search_settings("telegram:456"),
                UserSearchSettings(destination="KIX"),
            )
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
