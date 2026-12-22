from __future__ import annotations

import base64
import hashlib
import hmac
import json
import tempfile
import unittest
import asyncio
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    expected_line_command_quick_reply_items,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
)
from travelbot.api import _handle_event, create_app
from travelbot.config import load_settings
from travelbot.fast_flights_provider import FastFlightsProvider
from travelbot.bot.commands import NOTIFY_USAGE_MESSAGE
from travelbot.bot.line import _message_objects
from travelbot.bot.message import CarouselMessage
from travelbot.models import UserSearchSettings
from travelbot.provider import UnconfiguredFlightProvider
from travelbot.service import SOURCE_UNCONFIGURED_MESSAGE
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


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
        settings = load_settings(root / "config.example.json", environ={})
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
            self.assertEqual(settings.daily_search_limit, 10)
            self.assertFalse(hasattr(settings, "daily_at"))
        finally:
            store.close()

    async def test_default_app_assembles_fast_flights_provider_without_network(self) -> None:
        app = create_app(
            self.settings,
            transport=self.line,
            store=self.store,
            start_scheduler=False,
        )
        self.assertIsInstance(app.state.provider, FastFlightsProvider)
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
                            "text": "/query",
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers={"x-line-signature": signature, "content-type": "application/json"},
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
                                    "text": "/query",
                                },
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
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
                        "message": {"type": "text", "text": "/query"},
                    }
                ]
            }
        ).encode()
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers={"x-line-signature": signature, "content-type": "application/json"},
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
                "message": {"type": "text", "text": "/query"},
            },
            {
                "type": "message",
                "webhookEventId": "room-source",
                "replyToken": "reply-room",
                "source": {"type": "room", "roomId": "R-1", "userId": "U-r"},
                "message": {"type": "text", "text": "/query"},
            },
            {
                "type": "message",
                "webhookEventId": "missing-user",
                "replyToken": "reply-missing",
                "source": {"type": "user"},
                "message": {"type": "text", "text": "/query"},
            },
            {
                "type": "message",
                "webhookEventId": "blank-user",
                "replyToken": "reply-blank",
                "source": {"type": "user", "userId": "   "},
                "message": {"type": "text", "text": "/query"},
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
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers={"x-line-signature": signature, "content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        await asyncio.wait_for(self.store.event_processed.wait(), timeout=1)
        self.assertEqual(self.line.replies, [])
        self.assertEqual(provider.plans, [])

    async def test_AC1_follow_gets_welcome_with_quick_reply(self) -> None:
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
        for command in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(command, message.text)
        self.assertIn("HH:MM", message.text)
        self.assertIn("off", message.text)
        self.assertNotIn("/days", message.text)
        for chinese in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertNotIn(chinese, message.text)
        objects = _message_objects(self.line.reply_requests[0][1])
        self.assertEqual(
            objects[0]["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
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
            "message": {"id": "message-b", "type": "text", "text": "/query"},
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

    async def test_AC14_postback_registers_any_user_and_invalid_does_not(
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
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-new"),)
        )
        # Duplicate event is processed once (no state change).
        await _handle_event(
            valid, self.settings, self.app.state.service, self.store
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-new"),)
        )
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
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-new"),)
        )
        # Invalid postbacks (bad date / missing reply token) did not consume
        # their webhookEventId.
        self.assertTrue(self.store.claim_webhook_event("pb-invalid", NOW))
        self.assertTrue(self.store.claim_webhook_event("pb-no-token", NOW))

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
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        return await self.client.post(
            "/webhook",
            content=body,
            headers={
                "x-line-signature": signature,
                "content-type": "application/json",
            },
        )

    async def _wait_for_replies(self, count: int) -> None:
        for _ in range(100):
            if len(self.line.reply_requests) >= count:
                return
            await asyncio.sleep(0)
        self.fail(f"expected at least {count} LINE replies")

    async def test_line_date_picker_postbacks_round_trip_through_signed_webhook(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        await self._send_command("dates-start", "U-allowed", "/dates")
        self.assertEqual(len(self.line.reply_requests), 1)
        prompt = _message_objects(self.line.reply_requests[0][1])[0]
        start_action = prompt["quickReply"]["items"][1]["action"]
        self.assertEqual(start_action["type"], "datetimepicker")
        self.assertEqual(start_action["mode"], "date")

        start_event = {
            "type": "postback",
            "webhookEventId": "pb-start",
            "replyToken": "pb-start-reply",
            "source": {"type": "user", "userId": "U-allowed"},
            "postback": {
                "data": start_action["data"],
                "params": {"date": "2027-02-08"},
            },
        }
        response = await self._post_signed_events([start_event])
        self.assertEqual(response.status_code, 200)
        await self._wait_for_replies(2)
        self.assertEqual(self.line.reply_requests[1][0], "pb-start-reply")
        end_prompt = _message_objects(self.line.reply_requests[1][1])[0]
        end_action = end_prompt["quickReply"]["items"][1]["action"]
        self.assertEqual(end_action["data"], "line_settings:dates_end")
        self.assertEqual(end_action["min"], "2027-02-08")
        self.assertEqual(end_action["max"], "2100-12-31")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            UserSearchSettings(),
        )

        end_event = {
            "type": "postback",
            "webhookEventId": "pb-end",
            "replyToken": "pb-end-reply",
            "source": {"type": "user", "userId": "U-allowed"},
            "postback": {
                "data": end_action["data"],
                "params": {"date": "2027-02-21"},
            },
        }
        response = await self._post_signed_events([end_event])
        self.assertEqual(response.status_code, 200)
        await self._wait_for_replies(3)
        self.assertEqual(self.line.reply_requests[2][0], "pb-end-reply")
        settings = self.store.get_user_search_settings("line:U-allowed")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 21)),
        )
        self.assertEqual(
            self.line.reply_requests[2][1][0].text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-02-21。",
        )

        response = await self._post_signed_events([end_event])
        self.assertEqual(response.status_code, 200)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(len(self.line.reply_requests), 3)

        stale_event = {
            "type": "postback",
            "webhookEventId": "pb-stale",
            "replyToken": "pb-stale-reply",
            "source": {"type": "user", "userId": "U-allowed"},
            "postback": {
                "data": start_action["data"],
                "params": {"date": "2027-03-01"},
            },
        }
        response = await self._post_signed_events([stale_event])
        self.assertEqual(response.status_code, 200)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(len(self.line.reply_requests), 3)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC1_slash_commands_set_get_and_reset_through_webhook(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        await self._send_command("dest-set", "U-allowed", "/destination kix")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed").destination, "KIX"
        )
        self.assertIn("KIX", self.line.reply_requests[0][1][0].text)
        await self._send_command("dates-set", "U-allowed", "/dates 2027-02-08 2027-03-21")
        settings = self.store.get_user_search_settings("line:U-allowed")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 3, 21)),
        )
        self.assertIn("2027-02-08", self.line.reply_requests[1][1][0].text)
        self.assertIn("2027-03-21", self.line.reply_requests[1][1][0].text)
        await self._send_command("airlines-toggle", "U-allowed", "/airlines toggle ci")
        settings = self.store.get_user_search_settings("line:U-allowed")
        self.assertNotIn("CI", settings.airlines or ())
        self.assertIn("目前航空公司", self.line.reply_requests[2][1][0].text)

        await self._send_command("dest-get", "U-allowed", "/destination")
        self.assertIn("KIX", self.line.reply_requests[3][1][0].text)
        await self._send_command("dates-get", "U-allowed", "/dates")
        self.assertIn("2027-02-08", self.line.reply_requests[4][1][0].text)
        await self._send_command("airlines-get", "U-allowed", "/airlines")
        self.assertIn("目前航空公司", self.line.reply_requests[5][1][0].text)

        await self._send_command("reset", "U-allowed", "/reset")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            UserSearchSettings(),
        )
        reset_text = self.line.reply_requests[6][1][0].text
        self.assertIn("FUK", reset_text)
        self.assertIn("2026-12-15", reset_text)
        self.assertIn("2026-12-22", reset_text)
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("天", reset_text)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)
        for reply_index in (0, 1, 2):
            payload = _message_objects(
                self.line.reply_requests[reply_index][1]
            )[0]
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )

    async def test_AC1b_invalid_slash_commands_reply_error_without_side_effects(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        self.store.save_user_search_settings("line:U-allowed",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("CI",),
            ),
            NOW,
        )
        baseline = self.store.get_user_search_settings("line:U-allowed")
        self.store.save_notify_setting(
            "line:U-allowed", "21:30", date(2026, 12, 22), NOW
        )
        notify_baseline = self.store.get_notify_setting("line:U-allowed")
        invalid_cases = (
            ("/reset 8", "請直接傳送「/reset」，即可清除個人設定。"),
            ("/destination TPE", "目的地不得與出發地相同（TPE）。"),
            ("/destination ab1", "目的地需為 3 碼 IATA 機場代碼。"),
            (
                "/dates 2026-12-13 2026-12-20",
                "出發日不得早於今天。",
            ),
            (
                "/dates 2027-02-09 2027-02-08",
                "出發日不得晚於回程日。",
            ),
            (
                "/dates 2027-02-08",
                "用法：/dates <出發日> <回程日>，"
                "例如：/dates 2027-02-08 2027-02-15。",
            ),
            (
                "/airlines toggle C",
                "航空公司代碼需為 2 碼英數，例如：/airlines toggle CI。",
            ),
            (
                "/airlines add CI",
                "用法：/airlines 查看清單，或 /airlines toggle <2碼代碼>、"
                "/airlines add、/airlines reset。",
            ),
            ("/query abc", "請直接傳送「/query」執行立即查詢。"),
            ("/notify 9:00", NOTIFY_USAGE_MESSAGE),
            ("/notify on", NOTIFY_USAGE_MESSAGE),
            ("/notify off extra", NOTIFY_USAGE_MESSAGE),
        )
        for index, (text, expected) in enumerate(invalid_cases):
            with self.subTest(text=text):
                await self._send_command(f"invalid-{index}", "U-allowed", text)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-allowed"), baseline
                )
                self.assertEqual(
                    self.store.get_notify_setting("line:U-allowed"),
                    notify_baseline,
                )
                self.assertEqual(
                    self.line.reply_requests[index][1][0].text,
                    expected,
                )
        self.assertEqual(len(self.line.reply_requests), len(invalid_cases))
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC1b_any_user_slash_command_is_accepted(self) -> None:
        provider = FakeFlightProvider()
        self.app.state.service.provider = provider
        await self._send_command(
            "dates-other", "U-other", "/dates 2027-02-08 2027-02-15"
        )
        self.assertEqual(len(self.line.reply_requests), 1)
        self.assertIn("2027-02-08", self.line.reply_requests[0][1][0].text)
        settings = self.store.get_user_search_settings("line:U-other")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 15)),
        )
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-other"),)
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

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
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC3_help_command_replies_welcome_through_webhook(self) -> None:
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
        await self._send_command("help", "U-allowed", "/help")
        self.assertEqual(len(self.line.reply_requests), 1)
        message = self.line.reply_requests[0][1][0]
        self.assertIn("歡迎", message.text)
        self.assertIn("TPE ⇄ FUK", message.text)
        for command in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(command, message.text)
        self.assertIn("HH:MM", message.text)
        self.assertIn("off", message.text)
        self.assertNotIn("/days", message.text)
        payload = _message_objects(self.line.reply_requests[0][1])[0]
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-allowed"),
            saved_settings,
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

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
                        "message": {"type": "text", "text": "/query abc"},
                    }
                ]
            },
            ensure_ascii=False,
        ).encode()
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers={"x-line-signature": signature, "content-type": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        await self.line.reply_event.wait()
        self.assertEqual(self.line.replies[0][0], "reply-malformed")
        self.assertIn("/query", self.line.replies[0][1].text)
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
        self.store.save_notify_setting(
            "line:U-allowed", "09:00", NOW.date(), NOW
        )
        await self._send_command("query-notify-on", "U-allowed", "/query")
        self.assertEqual(
            self.line.reply_requests[-1][1][0].text,
            "查詢中，完成後會再傳送結果。",
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertIsInstance(
            self.line.push_requests[0][1][0], CarouselMessage
        )
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        self.store.disable_notify("line:U-allowed", NOW)
        await self._send_command("query-notify-off", "U-allowed", "/query")
        self.assertEqual(len(self.line.reply_requests), 2)
        self.assertIsInstance(
            self.line.reply_requests[-1][1][0], CarouselMessage
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertFalse(
            self.store.get_notify_setting("line:U-allowed").enabled
        )

    async def test_shutdown_cancels_inflight_notify_delivery_task(
        self,
    ) -> None:
        class BlockingProvider:
            configured = True

            def __init__(self) -> None:
                self.started = asyncio.Event()
                self.cancelled = asyncio.Event()
                self._never = asyncio.Event()

            async def search(self, criteria, *, now):
                self.started.set()
                try:
                    await self._never.wait()
                except asyncio.CancelledError:
                    self.cancelled.set()
                    raise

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
        app.state.store.save_notify_setting(
            "line:U-a", "09:00", NOW.date(), NOW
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


if __name__ == "__main__":
    unittest.main()
