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

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    expected_line_command_quick_reply_items,
    make_date_result,
    make_offer,
    make_settings,
    register_recipients,
)
from travelbot.api import create_app
from travelbot.bot.line import _message_objects
from travelbot.bot.message import CarouselMessage
from travelbot.models import UserSearchSettings
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


class TrackingStore(NotificationStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.event_claimed = asyncio.Event()

    def claim_webhook_event(self, event_id, now):
        claimed = super().claim_webhook_event(event_id, now)
        self.event_claimed.set()
        return claimed


class BehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = make_settings(
            self.root,
            daily_search_limit=10,
        )
        self.store = TrackingStore(self.root / "state.sqlite3")
        register_recipients(self.store, line=("U-a", "U-b"), now=NOW)
        for user_id in ("U-a", "U-b"):
            self.store.save_user_search_settings(
                f"line:{user_id}",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 14),
                ),
                NOW,
            )
        self.provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
                make_date_result(
                    date(2027, 2, 9),
                    offers=(
                        make_offer(
                            departure_date=date(2027, 2, 9),
                            return_date=date(2027, 2, 14),
                            total_price_twd=15000,
                        ),
                    ),
                ),
            )
        )
        self.line = FakeLineClient()
        self.app = create_app(
            self.settings,
            provider=self.provider,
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

    async def _wait_until(self, predicate, timeout: float = 2.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail("Timed out waiting for behavior assertion.")
            await asyncio.sleep(0)

    async def _post_event(self, event: dict) -> int:
        body = json.dumps({"events": [event]}, ensure_ascii=False).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                self.settings.line_channel_secret.encode(),
                body,
                hashlib.sha256,
            ).digest()
        ).decode()
        response = await self.client.post(
            "/webhook",
            content=body,
            headers={
                "x-line-signature": signature,
                "content-type": "application/json",
            },
        )
        return response.status_code

    def _message_event(self, event_id: str, user_id: str, text: str = "/query") -> dict:
        return {
            "type": "message",
            "webhookEventId": event_id,
            "replyToken": f"{event_id}-reply",
            "source": {"type": "user", "userId": user_id},
            "message": {"id": event_id, "type": "text", "text": text},
        }

    def _follow_event(self, event_id: str, user_id: str) -> dict:
        return {
            "type": "follow",
            "webhookEventId": event_id,
            "replyToken": f"{event_id}-reply",
            "source": {"type": "user", "userId": user_id},
            "follow": {"isUnblocked": False},
        }

    async def test_AC1_same_day_queries_share_cache_and_quick_reply(self) -> None:
        self.assertEqual(
            await self._post_event(self._message_event("msg-1", "U-a")), 200
        )
        await self._wait_until(
            lambda: len(self.line.reply_requests) == 1
            and len(self.line.push_requests) == 1
        )
        self.assertEqual(
            self.line.reply_requests[0][1][0].text,
            "查詢中，完成後會再傳送結果。",
        )
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        self.assertEqual(
            await self._post_event(self._message_event("msg-2", "U-b")), 200
        )
        await self._wait_until(lambda: len(self.line.reply_requests) == 2)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        first = self.line.push_requests[0][1][0]
        second = self.line.reply_requests[1][1][0]
        self.assertEqual(first, second)
        for request in self.line.reply_requests:
            payload = _message_objects(request[1])[0]
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )

    async def test_AC2_scheduled_push_then_manual_query_uses_cache(self) -> None:
        result = await self.app.state.service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-b"],
        )
        self.assertEqual(self.store.search_count(NOW.date()), 1)

        self.assertEqual(
            await self._post_event(self._message_event("msg-3", "U-a")), 200
        )
        await self._wait_until(lambda: len(self.line.reply_requests) == 1)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(
            self.line.push_requests[0][1][0],
            self.line.reply_requests[0][1][0],
        )

    async def test_AC8_quota_exhausted_with_cache_still_replies(self) -> None:
        settings = make_settings(
            self.root,
            daily_search_limit=1,
        )
        store = TrackingStore(self.root / "quota.sqlite3")
        register_recipients(store, line=("U-a", "U-b"), now=NOW)
        for user_id in ("U-a", "U-b"):
            store.save_user_search_settings(
                f"line:{user_id}",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 14),
                ),
                NOW,
            )
        line = FakeLineClient()
        provider = FakeFlightProvider(self.provider.results)
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )
        try:
            result = await app.state.service.run_daily_search(NOW)
            self.assertEqual(result.status, "notified")
            self.assertEqual(store.search_count(NOW.date()), 1)
            event = self._message_event("msg-quota", "U-a")
            body = json.dumps({"events": [event]}, ensure_ascii=False).encode()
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
            await self._wait_until(lambda: len(line.reply_requests) == 1)
            self.assertIsInstance(line.reply_requests[0][1][0], CarouselMessage)
            self.assertEqual(store.search_count(NOW.date()), 1)
        finally:
            await client.aclose()
            store.close()

    async def test_AC10_follow_welcome_and_duplicate_event_once(self) -> None:
        event = self._follow_event("follow-1", "U-a")
        self.assertEqual(await self._post_event(event), 200)
        await self._wait_until(lambda: len(self.line.reply_requests) == 1)
        welcome = self.line.reply_requests[0][1][0]
        self.assertIn("歡迎", welcome.text)
        self.assertIn("TPE ⇄ FUK", welcome.text)
        for command in ("/query", "/destination", "/days", "/dates", "/reset"):
            self.assertIn(command, welcome.text)
        payload = _message_objects(self.line.reply_requests[0][1])[0]
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )

        self.store.event_claimed.clear()
        self.assertEqual(await self._post_event(event), 200)
        await asyncio.wait_for(self.store.event_claimed.wait(), timeout=1)
        self.assertEqual(len(self.line.reply_requests), 1)

    async def test_AC12_partial_push_failure_continues_without_retry(self) -> None:
        self.line.fail_push_request_at = 1
        result = await self.app.state.service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-b"],
        )
        self.assertEqual(
            [recipient for recipient, _ in self.line.pushes], ["U-b"]
        )
        again = await self.app.state.service.run_daily_search(NOW)
        self.assertEqual(again.status, "already_run")
        self.assertEqual(len(self.line.push_requests), 2)


if __name__ == "__main__":
    unittest.main()
