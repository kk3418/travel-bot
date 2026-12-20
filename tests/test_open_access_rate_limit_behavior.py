from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import sqlite3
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
from travelbot.config import ConfigurationError, load_settings
from travelbot.models import UserNotifySettings, UserSearchSettings
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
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
    "origin": "TPE",
    "destination": "FUK",
    "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
    "daily_search_limit": 10,
    "state_file": "data/travelbot.sqlite3",
}
OLD_V3_SCHEMA = """
CREATE TABLE schedule_runs (
    local_date TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE webhook_events (
    event_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE source_budget_daily (
    local_date TEXT PRIMARY KEY,
    manual_queries INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE user_search_settings (
    user_id TEXT PRIMARY KEY,
    destination TEXT,
    trip_days INTEGER,
    date_start TEXT,
    date_end TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE telegram_poll_state (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE registered_recipients (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    user_id TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE(channel, user_id)
);
CREATE TABLE app_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
PRAGMA user_version = 3;
"""


class BehaviorProvider:
    configured = True

    def __init__(self) -> None:
        self.plans = []

    async def search(self, plan, *, now):
        self.plans.append(plan)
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


class StaticProvider:
    configured = True

    def __init__(self, results) -> None:
        self.results = results
        self.plans = []

    async def search(self, plan, *, now):
        self.plans.append(plan)
        return self.results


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
                        "params": {"date": "2027-03-01"},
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
                    (date(2027, 2, 8), date(2027, 3, 1)),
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

                # Settings commands keep working while rate-limited: retired
                # /days is silent, while /airlines toggles the personal list.
                replies_before = len(line.reply_requests)
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("days-c", "U-c", "/days 8")],
                )
                await asyncio.sleep(0.15)
                self.assertEqual(len(line.reply_requests), replies_before)
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-c"),
                    UserSearchSettings(destination="NRT"),
                )
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [
                        self._message_event(
                            "airlines-c", "U-c", "/airlines toggle CX"
                        )
                    ],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn(
                    "目前航空公司：BR、CI、IT、JL、JX",
                    line.reply_requests[-1][1][0].text,
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-c").airlines,
                    ("BR", "CI", "IT", "JL", "JX"),
                )

                # Daily push requires opt-in /notify (default disabled).
                self.assertFalse(
                    app.state.store.get_notify_setting("line:U-a").enabled
                )
                self.assertFalse(
                    app.state.store.get_notify_setting("line:U-c").enabled
                )
                for key in ("line:U-a", "line:U-c"):
                    app.state.store.save_notify_setting(
                        key, "09:00", NOW.date(), NOW
                    )

                # Daily push is not blocked by the short limit but still
                # records a provider search event. U-a and U-b have cached
                # groups (U-b is not registered yet? use U-c's uncached NRT).
                result = await app.state.service.run_daily_search(NOW)
                self.assertEqual(result.status, "notified")
                self.assertEqual(len(provider.plans), 3)
                self.assertEqual(app.state.store.search_count(NOW.date()), 3)
                self.assertEqual(
                    app.state.store.recent_search_count(NOW, 60), 3
                )
                # U-a received the LINE daily push for its cached FUK group
                # and U-c's NRT group was searched and pushed.
                self.assertTrue(
                    any(
                        recipient == "U-a"
                        for recipient, _ in line.push_requests
                    )
                )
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
            self.assertIn("/airlines", telegram.replies[-1][1].text)
            self.assertIn("/notify", telegram.replies[-1][1].text)
            self.assertIn("HH:MM", telegram.replies[-1][1].text)
            self.assertNotIn("/days", telegram.replies[-1][1].text)
            self.assertNotIn("天數", telegram.replies[-1][1].text)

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


    async def test_AC_A18_api_cache_key_airlines_date_pair_trip_days_ignored_and_validation(
        self,
    ) -> None:
        config_path = write_config(
            self.root,
            rate_limit={"max_queries": 100, "window_minutes": 60},
            daily_search_limit=50,
        )
        settings = load_settings(
            config_path,
            environ={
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
        personal = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
            airlines=("CX",),
        )
        app.state.store.save_user_search_settings("line:U-personal", personal, NOW)
        server, task, port = await _start_server(app)
        try:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as client:
                first = await client.get(QUERY_PATH, headers=headers)
                self.assertEqual(first.status_code, 200)
                first_body = first.json()
                self.assertEqual(first_body["status"], "results")
                self.assertEqual(first_body["failed_dates"], [])
                self.assertEqual(len(first_body["offers"]), 1)
                offer = first_body["offers"][0]
                self.assertEqual(offer["origin"], "TPE")
                self.assertEqual(offer["destination"], "FUK")
                self.assertEqual(offer["departure_date"], "2026-12-15")
                self.assertEqual(offer["return_date"], "2026-12-22")
                self.assertEqual(offer["airline_code"], "BR")
                self.assertEqual(len(provider.plans), 1)
                plan = provider.plans[0]
                self.assertEqual(plan.destination, "FUK")
                self.assertEqual(plan.date_start, date(2026, 12, 15))
                self.assertEqual(plan.date_end, date(2026, 12, 22))
                self.assertEqual(
                    plan.airlines,
                    ("BR", "CI", "CX", "IT", "JL", "JX"),
                )
                self.assertNotIn("trip_days", plan.__dataclass_fields__)
                self.assertEqual(app.state.store.search_count(NOW.date()), 1)

                # Personal settings are ignored; old trip_days is ignored and
                # shares the same cache entry as the identical criteria.
                ignored = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={"trip_days": "6"},
                )
                self.assertEqual(ignored.status_code, 200)
                self.assertEqual(ignored.json(), first_body)
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(app.state.store.search_count(NOW.date()), 1)
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-personal"),
                    personal,
                )

                long_range = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={
                        "date_start": "2027-01-01",
                        "date_end": "2027-03-01",
                    },
                )
                self.assertEqual(long_range.status_code, 200)
                self.assertEqual(long_range.json()["status"], "results")
                self.assertEqual(len(provider.plans), 2)
                self.assertEqual(provider.plans[1].date_start, date(2027, 1, 1))
                self.assertEqual(provider.plans[1].date_end, date(2027, 3, 1))
                self.assertEqual(app.state.store.search_count(NOW.date()), 2)

                with_airlines = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={
                        "date_start": "2027-01-01",
                        "date_end": "2027-03-01",
                        "airlines": "ci, BR,jl",
                    },
                )
                self.assertEqual(with_airlines.status_code, 200)
                self.assertEqual(with_airlines.json()["status"], "results")
                self.assertEqual(len(provider.plans), 3)
                self.assertEqual(
                    provider.plans[2].airlines, ("BR", "CI", "JL")
                )
                self.assertEqual(app.state.store.search_count(NOW.date()), 3)

                reordered = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={
                        "date_start": "2027-01-01",
                        "date_end": "2027-03-01",
                        "airlines": "JL,CI,BR",
                    },
                )
                self.assertEqual(reordered.status_code, 200)
                self.assertEqual(reordered.json(), with_airlines.json())
                self.assertEqual(len(provider.plans), 3)
                self.assertEqual(app.state.store.search_count(NOW.date()), 3)

                different_airline = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={
                        "date_start": "2027-01-01",
                        "date_end": "2027-03-01",
                        "airlines": "CX",
                    },
                )
                self.assertEqual(different_airline.status_code, 200)
                self.assertEqual(different_airline.json()["status"], "results")
                self.assertEqual(len(provider.plans), 4)
                self.assertEqual(provider.plans[3].airlines, ("CX",))
                self.assertEqual(app.state.store.search_count(NOW.date()), 4)

                different_date = await client.get(
                    QUERY_PATH,
                    headers=headers,
                    params={
                        "date_start": "2027-01-02",
                        "date_end": "2027-03-01",
                        "airlines": "ci, BR,jl",
                    },
                )
                self.assertEqual(different_date.status_code, 200)
                self.assertEqual(different_date.json()["status"], "results")
                self.assertEqual(len(provider.plans), 5)
                self.assertEqual(provider.plans[4].date_start, date(2027, 1, 2))
                self.assertEqual(provider.plans[4].date_end, date(2027, 3, 1))
                self.assertEqual(app.state.store.search_count(NOW.date()), 5)

                plans_before = len(provider.plans)
                quota_before = app.state.store.search_count(NOW.date())
                invalid_cases = (
                    ({"airlines": ""}, "airlines"),
                    ({"airlines": "CI,C1X"}, "airlines"),
                    ({"airlines": "長榮航空"}, "airlines"),
                    ({"destination": "福岡"}, "destination"),
                    (
                        {
                            "date_start": "2026-12-13",
                            "date_end": "2026-12-20",
                        },
                        "date_start",
                    ),
                    (
                        {
                            "date_start": "2027-01-10",
                            "date_end": "2027-01-09",
                        },
                        "date_start",
                    ),
                    (
                        {
                            "date_start": "2027/01/01",
                            "date_end": "2027-01-02",
                        },
                        "date_start",
                    ),
                    ({"date_end": "2027/01/02"}, "date_end"),
                )
                for params, field in invalid_cases:
                    with self.subTest(params=params):
                        response = await client.get(
                            QUERY_PATH,
                            headers=headers,
                            params=params,
                        )
                        self.assertEqual(response.status_code, 400)
                        body = response.json()
                        self.assertEqual(
                            body["error"], "invalid_query_parameters"
                        )
                        self.assertEqual(body["field"], field)
                        self.assertEqual(len(provider.plans), plans_before)
                        self.assertEqual(
                            app.state.store.search_count(NOW.date()),
                            quota_before,
                        )
        finally:
            await _stop_server(server, task)

    async def test_AC_A18_v3_sqlite_upgrade_preserves_settings_and_airline_override(
        self,
    ) -> None:
        config_path = write_config(
            self.root,
            rate_limit={"max_queries": 100, "window_minutes": 60},
            daily_search_limit=50,
        )
        settings = load_settings(
            config_path,
            environ={"LINE_CHANNEL_SECRET": "channel-secret"},
        )
        settings.state_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(settings.state_path)
        with connection:
            connection.executescript(OLD_V3_SCHEMA)
            connection.execute(
                "INSERT INTO user_search_settings VALUES "
                "('line:U-old', 'KIX', 8, '2027-02-08', '2027-02-21', ?)",
                (NOW.isoformat(),),
            )
            connection.execute(
                "INSERT INTO registered_recipients (channel, user_id, registered_at) "
                "VALUES ('line', 'U-old', ?)",
                (NOW.isoformat(),),
            )
            connection.execute(
                "INSERT INTO source_budget_daily VALUES ('2026-12-14', 1, ?)",
                (NOW.isoformat(),),
            )
        connection.close()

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
            self.assertEqual(
                int(
                    app.state.store._connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0]
                ),
                3,
            )
            self.assertEqual(
                app.state.store.get_user_search_settings("line:U-old"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
            )
            self.assertIn(
                ("line", "U-old"), app.state.store.list_recipients()
            )
            self.assertEqual(app.state.store.search_count(NOW.date()), 1)
            # Upgraded v3 users keep data but daily push defaults to off.
            self.assertEqual(
                app.state.store.get_notify_setting("line:U-old"),
                UserNotifySettings(),
            )
            daily = await app.state.service.run_daily_search(NOW)
            self.assertEqual(daily.status, "no_due_users")
            self.assertEqual(line.push_requests, [])
            self.assertEqual(provider.plans, [])
            self.assertEqual(app.state.store.search_count(NOW.date()), 1)

            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as client:
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-old", "U-old", "/query")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                await asyncio.wait_for(line.push_event.wait(), timeout=2)
                self.assertEqual(len(provider.plans), 1)
                plan = provider.plans[0]
                self.assertEqual(plan.destination, "KIX")
                self.assertEqual(plan.date_start, date(2027, 2, 8))
                self.assertEqual(plan.date_end, date(2027, 2, 21))
                self.assertEqual(plan.departure_dates, (date(2027, 2, 8),))
                push_text = message_text_content(line.push_requests[-1][1][0])
                self.assertIn("TPE ⇄ KIX", push_text)
                self.assertIn("去程 2027-02-08", push_text)
                self.assertIn("回程 2027-02-21", push_text)
                self.assertEqual(app.state.store.search_count(NOW.date()), 2)

                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("a-old", "U-old", "/airlines toggle CX")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn(
                    "目前航空公司：BR、CI、IT、JL、JX",
                    line.reply_requests[-1][1][0].text,
                )
                self.assertEqual(
                    app.state.store.get_user_search_settings("line:U-old"),
                    UserSearchSettings(
                        destination="KIX",
                        date_start=date(2027, 2, 8),
                        date_end=date(2027, 2, 21),
                        airlines=("BR", "CI", "IT", "JL", "JX"),
                    ),
                )
        finally:
            await _stop_server(server, task)

        reopened = NotificationStore(settings.state_path)
        try:
            self.assertEqual(
                int(
                    reopened._connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0]
                ),
                3,
            )
            self.assertIn(("line", "U-old"), reopened.list_recipients())
            self.assertEqual(reopened.search_count(NOW.date()), 2)
            self.assertEqual(
                reopened.get_user_search_settings("line:U-old"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=("BR", "CI", "IT", "JL", "JX"),
                ),
            )
            reopened.save_user_search_settings(
                "line:U-old",
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=("JL",),
                ),
                NOW,
            )
            self.assertEqual(
                reopened.get_user_search_settings("line:U-old"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=("JL",),
                ),
            )
        finally:
            reopened.close()

    async def test_AC_A11_A14_api_23_offers_cap_and_error_contract(self) -> None:
        config_path = write_config(
            self.root,
            rate_limit={"max_queries": 100, "window_minutes": 60},
            daily_search_limit=50,
        )
        settings = load_settings(
            config_path,
            environ={"HTTP_QUERY_TOKEN": TOKEN},
        )
        offers = tuple(
            make_offer(
                departure_date=date(2026, 12, 15),
                return_date=date(2026, 12, 22),
                airline=f"測試航空{index + 1}",
                airline_code=("CI", "BR", "JL")[index % 3],
                total_price_twd=10000 + index * 100,
            )
            for index in range(23)
        )
        provider = StaticProvider(
            (
                make_date_result(
                    date(2026, 12, 15),
                    return_date=date(2026, 12, 22),
                    offers=tuple(reversed(offers)),
                ),
            )
        )
        app = create_app(
            settings,
            provider=provider,
            transport=FakeLineClient(),
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        try:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as client:
                response = await client.get(QUERY_PATH, headers=headers)
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["status"], "results")
                self.assertEqual(body["failed_dates"], [])
                self.assertEqual(len(body["offers"]), 20)
                self.assertEqual(
                    [offer["total_price_twd"] for offer in body["offers"]],
                    [10000 + index * 100 for index in range(20)],
                )
                required_fields = {
                    "origin",
                    "destination",
                    "departure_date",
                    "return_date",
                    "airline",
                    "airline_code",
                    "departure_time",
                    "arrival_time",
                    "duration_minutes",
                    "total_price_twd",
                    "booking_url",
                    "source",
                    "queried_at",
                }
                self.assertEqual(
                    set(body["offers"][0]), required_fields
                )
                for excluded in (12000, 12100, 12200):
                    self.assertNotIn(
                        excluded,
                        [offer["total_price_twd"] for offer in body["offers"]],
                    )
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(app.state.store.search_count(NOW.date()), 1)

                cached = await client.get(QUERY_PATH, headers=headers)
                self.assertEqual(cached.status_code, 200)
                self.assertEqual(cached.json(), body)
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(app.state.store.search_count(NOW.date()), 1)
        finally:
            await _stop_server(server, task)

        failure_root = self.root / "failure"
        failure_root.mkdir()
        failure_config = write_config(
            failure_root,
            rate_limit={"max_queries": 100, "window_minutes": 60},
            daily_search_limit=50,
        )
        failure_settings = load_settings(
            failure_config,
            environ={"HTTP_QUERY_TOKEN": TOKEN},
        )
        failure_provider = StaticProvider(
            (
                make_date_result(
                    date(2026, 12, 15),
                    return_date=date(2026, 12, 22),
                    status="error",
                    error_message="upstream down",
                ),
            )
        )
        failure_app = create_app(
            failure_settings,
            provider=failure_provider,
            transport=FakeLineClient(),
            start_scheduler=False,
            clock=lambda: NOW,
        )
        failure_server, failure_task, failure_port = await _start_server(
            failure_app
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{failure_port}"
            ) as client:
                response = await client.get(
                    QUERY_PATH,
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["status"], "error")
                self.assertEqual(body["message"], GLOBAL_ERROR_MESSAGE)
                self.assertEqual(body["offers"], [])
                self.assertEqual(body["failed_dates"], ["2026-12-15"])
        finally:
            await _stop_server(failure_server, failure_task)


    async def test_AC_B11_removed_schedule_config_fails_without_side_effects(
        self,
    ) -> None:
        for legacy_key in (
            {"schedule": {"daily_at": "09:00"}},
            {"daily_at": "09:00"},
        ):
            with self.subTest(legacy_key=legacy_key):
                config_path = write_config(self.root, **legacy_key)
                with self.assertRaises(ConfigurationError) as raised:
                    load_settings(
                        config_path,
                        environ={"LINE_CHANNEL_SECRET": "channel-secret"},
                    )
                self.assertIn("no longer supported", str(raised.exception))
                for key in legacy_key:
                    self.assertIn(key, str(raised.exception))
                self.assertEqual(
                    list(self.root.glob("data/*.sqlite3")), []
                )

        config_path = write_config(self.root)
        settings = load_settings(
            config_path,
            environ={"LINE_CHANNEL_SECRET": "channel-secret"},
        )
        self.assertFalse(hasattr(settings, "daily_at"))
        provider = BehaviorProvider()
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        try:
            self.assertFalse(hasattr(app.state.settings, "daily_at"))
            self.assertEqual(
                app.state.store.get_notify_setting("line:U-a"),
                UserNotifySettings(),
            )
        finally:
            app.state.store.close()


if __name__ == "__main__":
    unittest.main()
