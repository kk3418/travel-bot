from __future__ import annotations

import json
import tempfile
import unittest
import asyncio
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest import mock

import httpx

from tests.helpers import (
    search_event_count,
    NOW,
    BlockingProvider,
    FakeFlightProvider,
    FakeLineClient,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
    remove_notify_setting,
    render_line_message,
    seed_notify_setting,
    sign_line_webhook,
)
from travelbot.api import _handle_event, create_app
from travelbot.config import load_settings
from travelbot.google_flights_provider import GoogleFlightsProvider
from travelbot.bot.commands import RESULT_USAGE_MESSAGE
from travelbot.bot.line import HttpLineClient, LineApiError
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.models import UserSearchSettings
from travelbot.provider import RoutingFlightProvider, UnconfiguredFlightProvider
from travelbot.skyscanner_provider import SkyscannerProvider
from travelbot.service import SOURCE_UNCONFIGURED_MESSAGE
from travelbot.store import NotificationStore


class TrackingStore(NotificationStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.event_processed = asyncio.Event()

    def claim_webhook_event(self, event_id, now):
        claimed = super().claim_webhook_event(event_id, now)
        self.event_processed.set()
        return claimed


class WebhookApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(Path(self.temp_dir.name))
        self.store = TrackingStore(Path(self.temp_dir.name) / "state.sqlite3")
        self.line = FakeLineClient()
        self.app = create_app(
            self.settings,
            provider=UnconfiguredFlightProvider(),
            transport=self.line,
            store=self.store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.store.close()
        self.temp_dir.cleanup()

    async def test_health_reports_unconfigured_source(self) -> None:
        response = await self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["flight_source"], "unconfigured")

    async def test_example_config_builds_app_and_health(self) -> None:
        root = Path(__file__).resolve().parents[1]
        settings = load_settings(root / "config.example.json", environ={"PUBLIC_BASE_URL": "https://line-settings.example.test"})
        store = NotificationStore(":memory:")
        try:
            app = create_app(
                settings,
                provider=FakeFlightProvider(),
                transport=FakeLineClient(),
                store=store,
                start_scheduler=False,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get("/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "ok")
            self.assertEqual(settings.origin, "TPE")
            self.assertEqual(settings.destination, "FUK")
            self.assertFalse(hasattr(settings, "daily_search_limit"))
            self.assertFalse(hasattr(settings, "daily_at"))
        finally:
            store.close()

    async def test_default_app_assembles_routing_providers_without_network(self) -> None:
        app = create_app(
            self.settings,
            transport=self.line,
            store=self.store,
            start_scheduler=False,
        )
        self.assertIsInstance(app.state.provider, RoutingFlightProvider)
        self.assertIsInstance(
            app.state.provider.provider_for("google"), GoogleFlightsProvider
        )
        self.assertIsInstance(
            app.state.provider.provider_for("skyscanner"), SkyscannerProvider
        )
        self.assertTrue(app.state.provider.configured)
        await app.state.provider.close()

    async def test_rejects_bad_line_signature_before_processing(self) -> None:
        response = await self.client.post(
            "/webhook",
            content=b'{"events":[]}',
            headers={"x-line-signature": "invalid"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.line.replies, [])

    async def test_valid_immediate_query_reports_source_unconfigured(self) -> None:
        secret = self.settings.line_channel_secret
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "event-1",
                        "replyToken": "reply-1",
                        "source": {"type": "user", "userId": "U-allowed"},
                        "message": {
                            "id": "message-1",
                            "type": "text",
                            "text": "/result",
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
        response = await self.client.post(
            "/webhook",
            content=body,
            headers=sign_line_webhook(body, secret),
        )
        self.assertEqual(response.status_code, 200)
        await self.line.reply_event.wait()
        replies = self.line.replies
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][0], "reply-1")
        self.assertEqual(replies[0][1].text, SOURCE_UNCONFIGURED_MESSAGE)
        self.assertEqual(self.line.pushes, [])

    async def test_AC7_valid_immediate_query_replies_ack_then_pushes_carousel(
        self,
    ) -> None:
        settings = make_settings(Path(self.temp_dir.name))
        store = NotificationStore(":memory:")
        store.save_user_search_settings("line:U-allowed",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
            ),
            NOW,
        )
        line = FakeLineClient()
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                body = json.dumps(
                    {
                        "events": [
                            {
                                "type": "message",
                                "webhookEventId": "event-carousel",
                                "replyToken": "reply-carousel",
                                "source": {"type": "user", "userId": "U-allowed"},
                                "message": {
                                    "id": "message-carousel",
                                    "type": "text",
                                    "text": "/result",
                                },
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                response = await client.post(
                    "/webhook",
                    content=body,
                    headers=sign_line_webhook(
                        body, settings.line_channel_secret
                    ),
                )
            self.assertEqual(response.status_code, 200)
            await asyncio.wait_for(line.push_event.wait(), timeout=2)
            self.assertEqual(len(line.reply_requests), 1)
            self.assertEqual(
                line.reply_requests[0][1][0].text,
                "查詢中，完成後會再傳送結果。",
            )
            self.assertEqual(len(line.push_requests), 1)
            message = line.push_requests[0][1][0]
            self.assertIsInstance(message, CarouselMessage)
            self.assertIn("TPE ⇄ FUK", message_text_content(message))
        finally:
            store.close()

    async def test_AC1_any_user_is_accepted_and_registered(self) -> None:
        secret = self.settings.line_channel_secret
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "event-open",
                        "replyToken": "reply-1",
                        "source": {"type": "user", "userId": "U-other"},
                        "message": {"type": "text", "text": "/result"},
                    }
                ]
            }
        ).encode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers=sign_line_webhook(body, secret),
        )
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(self.line.reply_event.wait(), timeout=1)
        self.assertEqual(len(self.line.replies), 1)
        self.assertEqual(self.line.replies[0][0], "reply-1")
        self.assertEqual(
            self.line.replies[0][1].text, SOURCE_UNCONFIGURED_MESSAGE
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-other"),)
        )

    async def test_AC1_non_user_or_missing_user_id_events_are_ignored(self) -> None:
        events = (
            {
                "type": "message",
                "webhookEventId": "group-source",
                "replyToken": "reply-group",
                "source": {"type": "group", "groupId": "G-1", "userId": "U-g"},
                "message": {"type": "text", "text": "/result"},
            },
            {
                "type": "message",
                "webhookEventId": "room-source",
                "replyToken": "reply-room",
                "source": {"type": "room", "roomId": "R-1", "userId": "U-r"},
                "message": {"type": "text", "text": "/result"},
            },
            {
                "type": "message",
                "webhookEventId": "missing-user",
                "replyToken": "reply-missing",
                "source": {"type": "user"},
                "message": {"type": "text", "text": "/result"},
            },
            {
                "type": "message",
                "webhookEventId": "blank-user",
                "replyToken": "reply-blank",
                "source": {"type": "user", "userId": "   "},
                "message": {"type": "text", "text": "/result"},
            },
        )
        for event in events:
            with self.subTest(event=event["webhookEventId"]):
                await _handle_event(
                    event,
                    self.settings,
                    self.app.state.service,
                    self.store,
                )
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(self.store.list_recipients(), ())

    async def test_ignores_unrelated_text_without_reply_or_search(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        secret = self.settings.line_channel_secret
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "event-unrelated",
                        "replyToken": "reply-unrelated",
                        "source": {"type": "user", "userId": "U-allowed"},
                        "message": {"type": "text", "text": "你好"},
                    }
                ]
            },
            ensure_ascii=False,
        ).encode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers=sign_line_webhook(body, secret),
        )
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(self.store.event_processed.wait(), timeout=1)
        self.assertEqual(self.line.replies, [])
        self.assertEqual(provider.plans, [])

    async def test_AC1_follow_gets_welcome_without_quick_reply(self) -> None:
        event = {
            "type": "follow",
            "webhookEventId": "follow-1",
            "replyToken": "follow-reply",
            "source": {"type": "user", "userId": "U-allowed"},
            "follow": {"isUnblocked": False},
        }
        await _handle_event(
            event,
            self.settings,
            self.app.state.service,
            self.store,
        )
        self.assertEqual(len(self.line.reply_requests), 1)
        message = self.line.reply_requests[0][1][0]
        self.assertIn("歡迎", message.text)
        self.assertIn("TPE ⇄ FUK", message.text)
        self.assertIn("/result", message.text)
        self.assertIn("/settings", message.text)
        self.assertIn("立即查詢", message.text)
        self.assertIn("設定", message.text)
        self.assertNotIn("/help", message.text)
        for removed in (
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
            "/days",
        ):
            self.assertNotIn(removed, message.text)
        for chinese in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertNotIn(chinese, message.text)
        rendered = render_line_message(message)
        self.assertNotIn("quickReply", rendered)
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-allowed"),)
        )

    async def test_AC1_follow_from_another_user_is_accepted(self) -> None:
        event = {
            "type": "follow",
            "webhookEventId": "follow-b",
            "replyToken": "follow-b-reply",
            "source": {"type": "user", "userId": "U-b"},
            "follow": {"isUnblocked": True},
        }
        await _handle_event(
            event, self.settings, self.app.state.service, self.store
        )
        self.assertEqual(len(self.line.reply_requests), 1)
        self.assertEqual(self.line.reply_requests[0][0], "follow-b-reply")
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )

    async def test_AC1_another_user_can_query(self) -> None:
        event = {
            "type": "message",
            "webhookEventId": "message-b",
            "replyToken": "reply-b",
            "source": {"type": "user", "userId": "U-b"},
            "message": {"id": "message-b", "type": "text", "text": "/result"},
        }
        await _handle_event(
            event, self.settings, self.app.state.service, self.store
        )
        self.assertEqual(len(self.line.reply_requests), 1)
        self.assertEqual(self.line.reply_requests[0][0], "reply-b")
        self.assertEqual(
            self.line.reply_requests[0][1][0].text,
            SOURCE_UNCONFIGURED_MESSAGE,
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )

    async def test_malformed_event_type_is_ignored(self) -> None:
        await _handle_event(
            {"type": []},
            self.settings,
            self.app.state.service,
            self.store,
        )
        self.assertEqual(self.line.reply_requests, [])

    async def test_AC1_ADD3_follow_without_reply_token_still_registers(
        self,
    ) -> None:
        event = {
            "type": "follow",
            "webhookEventId": "follow-no-token",
            "source": {"type": "user", "userId": "U-allowed"},
            "follow": {"isUnblocked": False},
        }
        with self.assertLogs("travelbot.api", level="WARNING") as logs:
            await _handle_event(
                event,
                self.settings,
                self.app.state.service,
                self.store,
            )
        self.assertEqual(self.line.reply_requests, [])
        self.assertTrue(
            any("no reply token" in record.getMessage() for record in logs.records)
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-allowed"),)
        )
        # Duplicate delivery is a no-op (no extra reply/warning).
        await _handle_event(
            event,
            self.settings,
            self.app.state.service,
            self.store,
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-allowed"),)
        )

    async def test_AC4_unfollow_removes_registration_silently_and_keeps_settings(
        self,
    ) -> None:
        self.store.register_recipient("line", "U-a", NOW)
        self.store.register_recipient("line", "U-b", NOW)
        self.store.save_user_search_settings(
            "line:U-a", UserSearchSettings(destination="KIX"), NOW
        )
        event = {
            "type": "unfollow",
            "webhookEventId": "unfollow-a",
            "source": {"type": "user", "userId": "U-a"},
        }
        await _handle_event(
            event, self.settings, self.app.state.service, self.store
        )
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "KIX"
        )
        # Duplicate unfollow is a no-op; missing users are harmless.
        await _handle_event(
            event, self.settings, self.app.state.service, self.store
        )
        await _handle_event(
            {
                "type": "unfollow",
                "webhookEventId": "unfollow-missing",
                "source": {"type": "user", "userId": "U-missing"},
            },
            self.settings,
            self.app.state.service,
            self.store,
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )

    async def test_AC9_old_postbacks_are_silently_ignored_without_registration(
        self,
    ) -> None:
        valid = {
            "type": "postback",
            "webhookEventId": "pb-new",
            "replyToken": "pb-new-reply",
            "source": {"type": "user", "userId": "U-new"},
            "postback": {
                "data": "line_settings:dates_start",
                "params": {"date": "2027-02-08"},
            },
        }
        await _handle_event(
            valid, self.settings, self.app.state.service, self.store
        )
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(self.store.list_recipients(), ())
        # Duplicate event is ignored as a duplicate webhook event too.
        await _handle_event(
            valid, self.settings, self.app.state.service, self.store
        )
        self.assertEqual(self.store.list_recipients(), ())

        invalid = {
            "type": "postback",
            "webhookEventId": "pb-invalid",
            "replyToken": "pb-invalid-reply",
            "source": {"type": "user", "userId": "U-invalid"},
            "postback": {
                "data": "line_settings:dates_start",
                "params": {"date": "2027-02-30"},
            },
        }
        await _handle_event(
            invalid, self.settings, self.app.state.service, self.store
        )
        missing_reply_token = {
            **valid,
            "webhookEventId": "pb-no-token",
            "replyToken": "",
            "source": {"type": "user", "userId": "U-no-token"},
        }
        await _handle_event(
            missing_reply_token,
            self.settings,
            self.app.state.service,
            self.store,
        )
        self.assertEqual(self.store.list_recipients(), ())
        # Invalid postbacks (bad date / missing reply token) did not consume
        # their webhookEventId; valid postbacks are consumed on normalization.
        self.assertTrue(self.store.claim_webhook_event("pb-invalid", NOW))
        self.assertTrue(self.store.claim_webhook_event("pb-no-token", NOW))
        self.assertFalse(self.store.claim_webhook_event("pb-new", NOW))

    async def test_duplicate_follow_is_processed_once(self) -> None:
        event = {
            "type": "follow",
            "webhookEventId": "follow-duplicate",
            "replyToken": "follow-duplicate-reply",
            "source": {"type": "user", "userId": "U-allowed"},
            "follow": {"isUnblocked": False},
        }
        await _handle_event(
            event,
            self.settings,
            self.app.state.service,
            self.store,
        )
        await _handle_event(
            event,
            self.settings,
            self.app.state.service,
            self.store,
        )
        self.assertEqual(len(self.line.reply_requests), 1)

    async def _send_command(self, event_id: str, user_id: str, text: str) -> None:
        await _handle_event(
            {
                "type": "message",
                "webhookEventId": event_id,
                "replyToken": f"{event_id}-reply",
                "source": {"type": "user", "userId": user_id},
                "message": {"id": event_id, "type": "text", "text": text},
            },
            self.settings,
            self.app.state.service,
            self.store,
        )

    async def _post_signed_events(self, events: list[dict]) -> httpx.Response:
        secret = self.settings.line_channel_secret
        body = json.dumps({"events": events}, ensure_ascii=False).encode()
        return await self.client.post(
            "/webhook",
            content=body,
            headers=sign_line_webhook(body, secret),
        )

    async def _wait_for_replies(self, count: int) -> None:
        for _ in range(100):
            if len(self.line.reply_requests) >= count:
                return
            await asyncio.sleep(0)
        self.fail(f"expected at least {count} LINE replies")

    async def test_AC9_old_date_picker_postbacks_through_signed_webhook_are_noops(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        await self._send_command("dates-start", "U-allowed", "/dates")
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            UserSearchSettings(),
        )
        event = {
            "type": "postback",
            "webhookEventId": "pb-start",
            "replyToken": "pb-start-reply",
            "source": {"type": "user", "userId": "U-allowed"},
            "postback": {
                "data": "line_settings:dates_start",
                "params": {"date": "2027-02-08"},
            },
        }
        response = await self._post_signed_events([event])
        self.assertEqual(response.status_code, 200)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            UserSearchSettings(),
        )
        self.assertEqual(self.store.list_recipients(), ())
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_AC9_removed_line_setting_commands_through_webhook_are_noops(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        for index, text in enumerate(
            (
                "/query",
                "/query 8",
                "/destination kix",
                "/dates 2027-02-08 2027-03-21",
                "/airlines toggle ci",
                "/airlines add",
                "/airlines reset",
                "/notify 09:00",
                "/notify off",
                "/reset",
            )
        ):
            await self._send_command(f"removed-{index}", "U-removed", text)
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-removed"),
            UserSearchSettings(),
        )
        self.assertEqual(self.store.list_recipients(), ())
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_AC9_invalid_query_usage_errors_while_old_commands_are_noops(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        self.store.save_user_search_settings(
            "line:U-allowed",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("CI",),
            ),
            NOW,
        )
        baseline = self.store.get_user_search_settings("line:U-allowed")
        seed_notify_setting(
            self.store, "line:U-allowed", "21:30", date(2026, 12, 22), NOW
        )
        notify_baseline = self.store.get_notify_setting("line:U-allowed")
        await self._send_command("invalid-query", "U-allowed", "/result abc")
        self.assertEqual(
            self.line.reply_requests[-1][1][0].text, RESULT_USAGE_MESSAGE
        )
        for index, text in enumerate(
            (
                "/destination TPE",
                "/destination ab1",
                "/dates 2027-02-08",
                "/airlines toggle C",
                "/notify 9:00",
                "/reset 8",
            )
        ):
            with self.subTest(text=text):
                before = len(self.line.reply_requests)
                await self._send_command(
                    f"removed-invalid-{index}", "U-allowed", text
                )
                self.assertEqual(len(self.line.reply_requests), before)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-allowed"),
                    baseline,
                )
                self.assertEqual(
                    self.store.get_notify_setting("line:U-allowed"),
                    notify_baseline,
                )
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_AC9_any_user_settings_command_is_accepted(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        await self._send_command("settings-other", "U-other", "/settings")
        self.assertEqual(len(self.line.reply_requests), 1)
        message = self.line.reply_requests[0][1][0]
        self.assertIsInstance(message, StatusMessage)
        self.assertTrue(
            message.line_help_uri.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-other"),)
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_AC9_removed_help_command_is_silent_and_unregistered(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        await self._send_command("help-old", "U-help-old", "/help")
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(self.store.list_recipients(), ())
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_AC2_old_chinese_commands_are_silent(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        saved_settings = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
        )
        self.store.save_user_search_settings(
            "line:U-allowed", saved_settings, NOW
        )
        for index, text in enumerate(
            (
                "立即查詢",
                "立即查詢 5",
                "天數 8",
                "重設天數",
                "/查詢",
                "/目的地",
                "/目的地 FUK",
                "/天數 8",
                "/日期 2027-02-08 2027-02-21",
                "/重設",
                "/days",
                "/days 6",
                "/start",
            )
        ):
            await self._send_command(f"old-{index}", "U-allowed", text)
        self.assertEqual(self.line.reply_requests, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            saved_settings,
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_AC5_settings_command_through_webhook_returns_settings_link(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        saved_settings = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
        )
        self.store.save_user_search_settings(
            "line:U-allowed", saved_settings, NOW
        )
        await self._send_command("settings", "U-allowed", "/settings")
        self.assertEqual(len(self.line.reply_requests), 1)
        message = self.line.reply_requests[0][1][0]
        self.assertIsInstance(message, StatusMessage)
        self.assertTrue(
            message.line_help_uri.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        self.assertNotIn("/destination", message.text)
        self.assertNotIn("/dates", message.text)
        payload = render_line_message(message)
        self.assertEqual(payload["type"], "flex")
        self.assertEqual(
            payload["contents"]["body"]["contents"][1]["action"]["label"],
            "開啟設定",
        )
        self.assertEqual(
            payload["contents"]["body"]["contents"][1]["action"]["uri"],
            message.line_help_uri,
        )
        self.assertNotIn("quickReply", payload)
        short_token = message.line_help_uri.split("#token=", 1)[1]
        exchange = await self.client.post(
            "/api/line-web/token/exchange", json={"token": short_token}
        )
        self.assertEqual(exchange.status_code, 200)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            saved_settings,
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(search_event_count(self.store), 0)

    async def test_malformed_slash_query_gets_usage_without_search(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        secret = self.settings.line_channel_secret
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": "event-malformed",
                        "replyToken": "reply-malformed",
                        "source": {"type": "user", "userId": "U-allowed"},
                        "message": {"type": "text", "text": "/result abc"},
                    }
                ]
            },
            ensure_ascii=False,
        ).encode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers=sign_line_webhook(body, secret),
        )
        self.assertEqual(response.status_code, 200)
        await self.line.reply_event.wait()
        self.assertEqual(self.line.replies[0][0], "reply-malformed")
        self.assertIn("/result", self.line.replies[0][1].text)
        self.assertEqual(provider.plans, [])


    async def test_AC_B2_query_unaffected_by_notify_switch(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2026, 12, 15),
                    return_date=date(2026, 12, 22),
                    offers=(
                        make_offer(
                            departure_date=date(2026, 12, 15),
                            return_date=date(2026, 12, 22),
                        ),
                    ),
                ),
            )
        )
        self.app.state.service.provider = provider
        seed_notify_setting(
            self.store, "line:U-allowed", "09:00", NOW.date(), NOW
        )
        await self._send_command("query-notify-on", "U-allowed", "/result")
        self.assertEqual(
            self.line.reply_requests[-1][1][0].text,
            "查詢中，完成後會再傳送結果。",
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertIsInstance(
            self.line.push_requests[0][1][0], CarouselMessage
        )
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(search_event_count(self.store), 1)

        remove_notify_setting(self.store, "line:U-allowed")
        await self._send_command("query-notify-off", "U-allowed", "/result")
        self.assertEqual(len(self.line.reply_requests), 2)
        self.assertIsInstance(
            self.line.reply_requests[-1][1][0], CarouselMessage
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(search_event_count(self.store), 1)
        self.assertFalse(
            self.store.get_notify_setting("line:U-allowed").enabled
        )

    async def test_shutdown_cancels_inflight_notify_delivery_task(
        self,
    ) -> None:
        # Default shape: the first (and only) call parks on the release
        # event, which this test never sets, so shutdown must cancel it.
        provider = BlockingProvider()

        root = Path(self.temp_dir.name) / "shutdown"
        root.mkdir()
        settings = make_settings(root)
        provider = BlockingProvider()
        line = FakeLineClient()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        app.state.store.register_recipient("line", "U-a", NOW)
        seed_notify_setting(
            app.state.store, "line:U-a", "09:00", NOW.date(), NOW
        )
        async with app.router.lifespan_context(app):
            result = await app.state.service.tick_due_notifications(NOW)
            self.assertEqual(result.status, "claimed")
            await asyncio.wait_for(provider.started.wait(), timeout=2)
            self.assertEqual(
                len(app.state.service._background_tasks), 1
            )
        self.assertTrue(app.state.service._closing)
        self.assertTrue(provider.cancelled.is_set())
        self.assertEqual(app.state.service._background_tasks, set())
        self.assertEqual(line.push_requests, [])


class LineRichMenuStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_AC7_provisioning_failure_logs_warning_and_health_ok(
        self,
    ) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name), telegram_bot_token=""
        )
        store = NotificationStore(":memory:")
        started = asyncio.Event()

        async def fail(self) -> str:
            started.set()
            raise LineApiError("rich menu provisioning failed")

        try:
            with mock.patch.object(
                HttpLineClient, "ensure_default_rich_menu", new=fail
            ):
                app = create_app(
                    settings,
                    provider=FakeFlightProvider(),
                    transport=None,
                    store=store,
                    start_scheduler=False,
                    provision_line_menu=True,
                )
                with self.assertLogs("travelbot.api", level="WARNING") as logs:
                    async with app.router.lifespan_context(app):
                        await asyncio.wait_for(started.wait(), timeout=1)
                        await asyncio.sleep(0)
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://test",
                        ) as client:
                            response = await client.get("/health")
                        self.assertEqual(response.status_code, 200)
            self.assertTrue(
                any(
                    "Could not provision LINE rich menu." in line
                    for line in logs.output
                )
            )
        finally:
            store.close()
            temp_dir.cleanup()

    async def test_AC5_provisioning_runs_on_startup_and_can_be_disabled(
        self,
    ) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        root = Path(temp_dir.name)
        try:
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    settings = make_settings(
                        root / str(enabled), telegram_bot_token=""
                    )
                    settings.state_path.parent.mkdir(parents=True, exist_ok=True)
                    called = asyncio.Event()

                    async def fake(self) -> str:
                        called.set()
                        return "richmenu-ready"

                    with mock.patch.object(
                        HttpLineClient, "ensure_default_rich_menu", new=fake
                    ):
                        app = create_app(
                            settings,
                            provider=FakeFlightProvider(),
                            transport=None,
                            start_scheduler=False,
                            provision_line_menu=enabled,
                        )
                        async with app.router.lifespan_context(app):
                            if enabled:
                                await asyncio.wait_for(
                                    called.wait(), timeout=1
                                )
                            else:
                                await asyncio.sleep(0)
                                self.assertFalse(called.is_set())
            # Blank LINE token skips provisioning even when enabled.
            settings = replace(
                make_settings(root / "blank", telegram_bot_token=""),
                line_channel_access_token="",
            )
            settings.state_path.parent.mkdir(parents=True, exist_ok=True)
            called = asyncio.Event()

            async def unexpected(self) -> str:
                called.set()
                return "should-not-run"

            with mock.patch.object(
                HttpLineClient,
                "ensure_default_rich_menu",
                new=unexpected,
            ):
                app = create_app(
                    settings,
                    provider=FakeFlightProvider(),
                    transport=None,
                    start_scheduler=False,
                    provision_line_menu=True,
                )
                async with app.router.lifespan_context(app):
                    await asyncio.sleep(0)
                    self.assertFalse(called.is_set())
        finally:
            temp_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
