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
    FakeTelegramClient,
    expected_line_command_quick_reply_items,
    make_date_result,
    make_offer,
    make_settings,
    register_recipients,
)
from travelbot.api import create_app
from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL, TransportRouter
from travelbot.bot.line import _message_objects, compose_carousel
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.telegram import compose_telegram, message_payloads
from travelbot.models import SearchOutcome, UserSearchSettings
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def _line_message_event(
    event_id: str, user_id: str, text: str = "/query"
) -> dict:
    return {
        "type": "message",
        "webhookEventId": event_id,
        "replyToken": f"{event_id}-reply",
        "source": {"type": "user", "userId": user_id},
        "message": {"id": event_id, "type": "text", "text": text},
    }


async def _post_signed_webhook(client, settings, event: dict) -> int:
    body = json.dumps({"events": [event]}, ensure_ascii=False).encode("utf-8")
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


def _make_offers(
    count: int,
    *,
    departure_date: date = date(2027, 2, 8),
    return_date: date = date(2027, 2, 14),
    base_price: int = 10000,
    step: int = 100,
) -> tuple:
    return tuple(
        make_offer(
            departure_date=departure_date,
            return_date=return_date,
            airline=f"測試航空{index + 1}",
            airline_code=("CI", "BR", "JL")[index % 3],
            total_price_twd=base_price + index * step,
        )
        for index in range(count)
    )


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
                    return_date=date(2027, 2, 14),
                    offers=(
                        make_offer(return_date=date(2027, 2, 14)),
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
        return await _post_signed_webhook(self.client, self.settings, event)

    def _message_event(
        self, event_id: str, user_id: str, text: str = "/query"
    ) -> dict:
        return _line_message_event(event_id, user_id, text)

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
            QUERY_IN_PROGRESS_MESSAGE,
        )
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.provider.plans[0].date_start, date(2027, 2, 8))
        self.assertEqual(self.provider.plans[0].date_end, date(2027, 2, 14))
        self.assertEqual(
            self.provider.plans[0].departure_dates, (date(2027, 2, 8),)
        )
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
            response = await _post_signed_webhook(client, settings, event)
            self.assertEqual(response, 200)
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
        for command in ("/query", "/destination", "/airlines", "/dates", "/reset"):
            self.assertIn(command, welcome.text)
        self.assertNotIn("/days", welcome.text)
        self.assertNotIn("天數", welcome.text)
        self.assertNotIn("14 天", welcome.text)
        self.assertIn("出發日", welcome.text)
        self.assertIn("回程日", welcome.text)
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

    async def test_AC_A11_A12_A13_daily_push_splits_line_and_telegram(
        self,
    ) -> None:
        settings = make_settings(
            self.root, telegram_bot_token="test-token"
        )
        store = TrackingStore(self.root / "split.sqlite3")
        register_recipients(
            store, line=("U-a",), telegram=("123",), now=NOW
        )
        for key in ("line:U-a", "telegram:123"):
            store.save_user_search_settings(
                key,
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 14),
                ),
                NOW,
            )
        offers = _make_offers(23)
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 14),
                    offers=tuple(reversed(offers)),
                ),
            )
        )
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        app = create_app(
            settings,
            provider=provider,
            transport=TransportRouter(
                {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
            ),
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
            self.assertEqual(len(provider.plans), 1)
            self.assertEqual(len(line.push_requests), 1)
            recipient, line_messages = line.push_requests[0]
            self.assertEqual(recipient, "U-a")
            self.assertEqual(len(line_messages), 4)
            self.assertTrue(
                all(
                    isinstance(message, CarouselMessage)
                    for message in line_messages
                )
            )
            self.assertEqual(
                [len(message.offers) for message in line_messages],
                [5, 5, 5, 5],
            )
            line_offers = tuple(
                offer
                for message in line_messages
                for offer in message.offers
            )
            self.assertEqual(
                [offer.total_price_twd for offer in line_offers],
                [10000 + index * 100 for index in range(20)],
            )
            for offer in line_offers:
                self.assertEqual(offer.departure_date, date(2027, 2, 8))
                self.assertEqual(offer.return_date, date(2027, 2, 14))
            line_payloads = _message_objects(line_messages)
            self.assertEqual(len(line_payloads), 4)
            for page, payload in enumerate(line_payloads):
                self.assertEqual(
                    payload["quickReply"]["items"],
                    expected_line_command_quick_reply_items(),
                )
                self.assertEqual(
                    payload["altText"],
                    "TPE ⇄ FUK 低價機票提醒：5 筆，"
                    f"最低 NT${10000 + page * 500:,}",
                )
                self.assertNotIn("天", payload["altText"])
                self.assertEqual(
                    len(payload["contents"]["contents"]), 5
                )
                serialized = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn("查價失敗", serialized)
                self.assertNotIn("部分日期", serialized)
                self.assertNotIn("⚠️", serialized)

            self.assertEqual(len(telegram.push_requests), 1)
            tg_recipient, tg_messages = telegram.push_requests[0]
            self.assertEqual(tg_recipient, "123")
            self.assertEqual(len(tg_messages), 4)
            self.assertEqual(
                [len(message.offers) for message in tg_messages],
                [5, 5, 5, 5],
            )
            tg_offers = tuple(
                offer for message in tg_messages for offer in message.offers
            )
            self.assertEqual(tg_offers, line_offers)
            tg_payloads = message_payloads(tg_messages)
            self.assertEqual(len(tg_payloads), 4)
            for payload in tg_payloads:
                self.assertEqual(payload["parse_mode"], "HTML")
                text = payload["text"]
                self.assertLessEqual(len(text), 4096)
                self.assertIn("<a href=", text)
                self.assertIn("<blockquote expandable>", text)
                self.assertNotIn("reply_markup", payload)
                self.assertEqual(text.count("✈️ 低價機票提醒"), 5)
                self.assertNotIn("查價失敗", text)
                self.assertNotIn("部分日期", text)
                self.assertNotIn("⚠️", text)

            # A cached /query returns the same 4 messages in one LINE reply
            # without calling the provider again or pushing a second time.
            self.assertEqual(
                await _post_signed_webhook(
                    client,
                    settings,
                    _line_message_event("split-query", "U-a"),
                ),
                200,
            )
            await self._wait_until(lambda: len(line.reply_requests) == 1)
            self.assertEqual(line.reply_requests[0][1], line_messages)
            self.assertEqual(len(line.push_requests), 1)
            self.assertEqual(len(provider.plans), 1)
            self.assertEqual(store.search_count(NOW.date()), 1)
        finally:
            await client.aclose()
            store.close()

    async def test_AC_A12_A13_compose_split_sizes_for_both_channels(self) -> None:
        cases = (
            (23, [5, 5, 5, 5]),
            (12, [5, 5, 2]),
            (7, [5, 2]),
            (5, [5]),
            (4, [4]),
        )
        for count, expected_pages in cases:
            with self.subTest(count=count):
                outcome = SearchOutcome(
                    status="results", offers=_make_offers(count)
                )
                line_messages = compose_carousel(outcome)
                self.assertEqual(
                    [len(message.offers) for message in line_messages],
                    expected_pages,
                )
                payloads = _message_objects(line_messages)
                self.assertEqual(len(payloads), len(expected_pages))
                for payload, page_size in zip(payloads, expected_pages):
                    self.assertEqual(
                        payload["quickReply"]["items"],
                        expected_line_command_quick_reply_items(),
                    )
                    self.assertIn(f"{page_size} 筆", payload["altText"])
                    self.assertNotIn("天", payload["altText"])
                    self.assertEqual(
                        len(payload["contents"]["contents"]), page_size
                    )

                tg_messages = compose_telegram(outcome)
                self.assertEqual(
                    [len(message.offers) for message in tg_messages],
                    expected_pages,
                )
                tg_payloads = message_payloads(tg_messages)
                self.assertEqual(len(tg_payloads), len(expected_pages))
                for payload, page_size in zip(tg_payloads, expected_pages):
                    self.assertEqual(payload["parse_mode"], "HTML")
                    self.assertLessEqual(len(payload["text"]), 4096)
                    self.assertNotIn("reply_markup", payload)
                    self.assertEqual(
                        payload["text"].count("✈️ 低價機票提醒"),
                        page_size,
                    )

        capped_line = compose_carousel(
            SearchOutcome(status="results", offers=_make_offers(23))
        )
        self.assertEqual(sum(len(m.offers) for m in capped_line), 20)
        capped_tg = compose_telegram(
            SearchOutcome(status="results", offers=_make_offers(23))
        )
        self.assertEqual(sum(len(m.offers) for m in capped_tg), 20)

    async def test_AC_A14_failure_warnings_removed_and_all_failure_paths(
        self,
    ) -> None:
        offer = make_offer(
            departure_date=date(2027, 2, 8),
            return_date=date(2027, 2, 14),
        )
        mixed = SearchOutcome(
            status="results",
            offers=(offer,),
            failed_dates=(date(2027, 2, 9), date(2027, 2, 10)),
        )
        line_messages = compose_carousel(mixed)
        self.assertEqual(len(line_messages), 1)
        self.assertIsInstance(line_messages[0], CarouselMessage)
        line_payload = _message_objects(line_messages)[0]
        serialized = json.dumps(line_payload, ensure_ascii=False)
        self.assertEqual(len(line_payload["contents"]["contents"]), 1)
        for forbidden in ("查價失敗", "部分日期", "⚠️"):
            self.assertNotIn(forbidden, serialized)

        tg_messages = compose_telegram(mixed)
        self.assertEqual(len(tg_messages), 1)
        tg_payload = message_payloads(tg_messages)[0]
        self.assertEqual(tg_payload["text"].count("✈️ 低價機票提醒"), 1)
        for forbidden in ("查價失敗", "部分日期", "⚠️", "失敗"):
            self.assertNotIn(forbidden, tg_payload["text"])

        settings = make_settings(
            self.root, daily_search_limit=10, query_token="api-token"
        )
        store = TrackingStore(self.root / "all-fail.sqlite3")
        register_recipients(store, line=("U-fail",), now=NOW)
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2026, 12, 15),
                    return_date=date(2026, 12, 22),
                    status="error",
                    error_message="upstream down",
                ),
            )
        )
        line = FakeLineClient()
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
            self.assertEqual(
                await _post_signed_webhook(
                    client,
                    settings,
                    _line_message_event("all-fail-query", "U-fail"),
                ),
                200,
            )
            await self._wait_until(
                lambda: len(line.reply_requests) == 1
                and len(line.push_requests) == 1
            )
            self.assertEqual(
                line.reply_requests[0][1][0].text,
                QUERY_IN_PROGRESS_MESSAGE,
            )
            pushed = line.push_requests[0][1]
            self.assertEqual(len(pushed), 1)
            self.assertIsInstance(pushed[0], StatusMessage)
            self.assertEqual(pushed[0].text, GLOBAL_ERROR_MESSAGE)
            self.assertEqual(len(provider.plans), 1)
            self.assertEqual(store.search_count(NOW.date()), 1)

            pushes_before = len(line.pushes)
            daily = await app.state.service.run_daily_search(NOW)
            self.assertEqual(daily.status, "provider_error")
            self.assertEqual(len(line.push_requests), 1)
            self.assertEqual(len(line.pushes), pushes_before)

            api_response = await client.get(
                "/explore-flights-price",
                headers={"Authorization": "Bearer api-token"},
            )
            self.assertEqual(api_response.status_code, 200)
            body = api_response.json()
            self.assertEqual(body["status"], "error")
            self.assertEqual(body["message"], GLOBAL_ERROR_MESSAGE)
            self.assertEqual(body["offers"], [])
            self.assertEqual(body["failed_dates"], ["2026-12-15"])

            service = app.state.service
            self.assertEqual(
                service.format_push_messages(
                    "line", SearchOutcome(status="no_results")
                ),
                (),
            )
            no_results = service.format_outcome_messages(
                "line", SearchOutcome(status="no_results")
            )
            self.assertEqual(len(no_results), 1)
            self.assertEqual(
                no_results[0].text, NO_PUSH_CONTENT_MESSAGE
            )
        finally:
            await client.aclose()
            store.close()


if __name__ == "__main__":
    unittest.main()
