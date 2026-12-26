"""Real-socket smoke tests for open access and the global rate limit.

Retained from the previous full behavior layer: this file now keeps two
end-to-end smokes over a real uvicorn socket (signed LINE webhook, real
SQLite, in-process fakes for provider/transports) — open-access
registration/import/unfollow and the short-window rate limit over HTTP and
chat. The detailed per-AC matrices live in test_api.py / test_service.py /
test_explore_flights_price_api.py.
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
    make_date_result,
    make_offer,
    seed_notify_setting,
)
from travelbot.api import create_app
from travelbot.bot.message import CarouselMessage
from travelbot.config import load_settings
from travelbot.models import UserSearchSettings
from travelbot.service import RATE_LIMITED_MESSAGE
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


class BehaviorProvider:
    configured = True

    def __init__(self) -> None:
        self.plans = []

    async def search(self, criteria, *, now, max_stops: int = 0):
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
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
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

                # A non-legacy user can request the settings link and query.
                line.reply_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [
                        self._message_event(
                            "help-new", "U-new", "/help"
                        )
                    ],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                help_message = line.reply_requests[-1][1][0]
                self.assertIn(
                    "https://line-settings.example.test/line/settings#token=",
                    help_message.line_help_uri,
                )
                app.state.store.save_user_search_settings(
                    "line:U-new",
                    UserSearchSettings(destination="KIX"),
                    NOW,
                )

                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("query-second", "U-second", "/result")],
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
                            "/result",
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
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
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
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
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
                # Search 1: chat /result from the legacy user (FUK).
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-a", "U-a", "/result")],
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

                # A new user can call /help (accepted and registered), then
                # their uncached /result gets a direct rate reply (no ACK/push).
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("help-c", "U-c", "/help")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                app.state.store.save_user_search_settings(
                    "line:U-c",
                    UserSearchSettings(destination="NRT"),
                    NOW,
                )
                line.reply_event.clear()
                line.push_event.clear()
                await self._post_line_events(
                    client,
                    settings,
                    [self._message_event("q-c", "U-c", "/result")],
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
                    [self._message_event("q-a-cache", "U-a", "/result")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIsInstance(
                    line.reply_requests[-1][1][0], CarouselMessage
                )
                self.assertEqual(
                    len(line.push_requests), push_requests_before
                )

                # Non-search commands keep working while rate-limited: /days
                # is silent, while /help returns the settings link.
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
                    [self._message_event("help-c2", "U-c", "/help")],
                )
                await asyncio.wait_for(line.reply_event.wait(), timeout=2)
                self.assertIn(
                    "/line/settings#token=",
                    line.reply_requests[-1][1][0].line_help_uri,
                )

                # Daily push requires opt-in /notify (default disabled).
                self.assertFalse(
                    app.state.store.get_notify_setting("line:U-a").enabled
                )
                self.assertFalse(
                    app.state.store.get_notify_setting("line:U-c").enabled
                )
                for key in ("line:U-a", "line:U-c"):
                    seed_notify_setting(
                        app.state.store, key, "09:00", NOW.date(), NOW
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


if __name__ == "__main__":
    unittest.main()
