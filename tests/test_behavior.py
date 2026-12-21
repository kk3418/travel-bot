from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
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
    message_text_content,
    register_recipients,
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
from travelbot.bot.commands import (
    NOTIFY_USAGE_MESSAGE,
    TELEGRAM_NOTIFY_USAGE_MESSAGE,
)
from travelbot.bot.line import _message_objects, compose_carousel
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.telegram import (
    compose_telegram,
    message_payloads,
    normalize_update,
)
from travelbot.models import (
    SearchCriteria,
    SearchOutcome,
    UserNotifySettings,
    UserSearchSettings,
)
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    TravelBotService,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
DAY1 = date(2026, 12, 21)
DAY2 = date(2026, 12, 22)


def _local(day: date, hhmm: str) -> datetime:
    hour, minute = (int(part) for part in hhmm.split(":"))
    return datetime(
        day.year,
        day.month,
        day.day,
        hour,
        minute,
        tzinfo=ZoneInfo("Asia/Taipei"),
    )


def _enable_notify(
    store: NotificationStore,
    *keys: str,
    at: str = "09:00",
    start_date: date | None = None,
) -> None:
    for key in keys:
        store.save_notify_setting(
            key, at, start_date or NOW.date(), NOW
        )


async def _send_line(
    service: TravelBotService,
    line: FakeLineClient,
    user_id: str,
    text: str,
):
    before = len(line.reply_requests)
    await service.handle_inbound(
        InboundEvent(
            recipient=Recipient(LINE_CHANNEL, user_id),
            target=ReplyTarget("reply-line", channel=LINE_CHANNEL),
            kind="message",
            text=text,
        )
    )
    if len(line.reply_requests) == before:
        return None
    return line.reply_requests[-1][1][0]


async def _send_follow(
    service: TravelBotService,
    line: FakeLineClient,
    user_id: str,
):
    before = len(line.reply_requests)
    await service.handle_inbound(
        InboundEvent(
            recipient=Recipient(LINE_CHANNEL, user_id),
            target=ReplyTarget("follow-reply", channel=LINE_CHANNEL),
            kind="welcome",
        )
    )
    if len(line.reply_requests) == before:
        return None
    return line.reply_requests[-1][1][0]


async def _send_unfollow(
    service: TravelBotService,
    user_id: str,
) -> None:
    await service.handle_inbound(
        InboundEvent(
            recipient=Recipient(LINE_CHANNEL, user_id),
            target=None,
            kind="unfollow",
        )
    )


async def _send_telegram(
    service: TravelBotService,
    settings,
    telegram: FakeTelegramClient,
    chat_id: int | str,
    text: str,
):
    before = len(telegram.reply_requests)
    event = normalize_update(
        {
            "update_id": 1,
            "message": {
                "chat": {"id": chat_id, "type": "private"},
                "text": text,
            },
        },
        settings,
    )
    assert event is not None
    await service.handle_inbound(event)
    if len(telegram.reply_requests) == before:
        return None
    return telegram.reply_requests[-1][1][0]


async def _run_daily(env, day: date, hhmm: str):
    env.clock[0] = _local(day, hhmm)
    return await env.service.run_daily_search(env.clock[0])


class PlanEchoProvider:
    """Fake provider that echoes the requested plan into one offer."""

    configured = True

    def __init__(
        self,
        *,
        fail_destinations: tuple[str, ...] = (),
        no_result_destinations: tuple[str, ...] = (),
        offers_count: int = 1,
        reverse_offers: bool = False,
    ) -> None:
        self.fail_destinations = set(fail_destinations)
        self.no_result_destinations = set(no_result_destinations)
        self.offers_count = offers_count
        self.reverse_offers = reverse_offers
        self.plans = []

    async def search(self, plan, *, now):
        self.plans.append(plan)
        if plan.destination in self.fail_destinations:
            raise RuntimeError("blocked destination")
        if plan.destination in self.no_result_destinations:
            return (
                make_date_result(
                    plan.date_start,
                    return_date=plan.date_end,
                    status="no_results",
                ),
            )
        offers = tuple(
            make_offer(
                origin=plan.origin,
                destination=plan.destination,
                departure_date=plan.date_start,
                return_date=plan.date_end,
                airline=f"測試航空{index + 1}",
                airline_code=plan.airlines[0],
                total_price_twd=10000 + index * 100,
            )
            for index in range(self.offers_count)
        )
        if self.reverse_offers:
            offers = tuple(reversed(offers))
        return (
            make_date_result(
                plan.date_start,
                return_date=plan.date_end,
                offers=offers,
            ),
        )


class BlockingPlanProvider:
    configured = True

    def __init__(self) -> None:
        self.plans = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def search(self, plan, *, now):
        self.plans.append(plan)
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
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
        _enable_notify(self.store, "line:U-a", "line:U-b")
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
            _enable_notify(store, "line:U-a", "line:U-b")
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
        for command in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(command, welcome.text)
        self.assertIn("HH:MM", welcome.text)
        self.assertIn("off", welcome.text)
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
        _enable_notify(self.store, "line:U-a", "line:U-b")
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
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "delivery_error",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "notified",
        )
        again = await self.app.state.service.run_daily_search(NOW)
        self.assertEqual(again.status, "no_due_users")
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
        _enable_notify(store, "line:U-a", "telegram:123")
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
            _enable_notify(store, "line:U-fail")
            daily = await app.state.service.run_daily_search(NOW)
            self.assertEqual(daily.status, "provider_error")
            self.assertEqual(len(line.push_requests), 1)
            self.assertEqual(len(line.pushes), pushes_before)
            self.assertEqual(len(provider.plans), 2)
            self.assertEqual(store.search_count(NOW.date()), 2)
            self.assertEqual(
                store.get_daily_push_state("line:U-fail", NOW.date()),
                "provider_error",
            )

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


class NotifyBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = make_settings(
            self.root,
            daily_search_limit=10,
            rate_limit_max_queries=10,
            rate_limit_window_minutes=60,
        )
        self.provider = PlanEchoProvider()
        self.line = FakeLineClient()
        self.telegram = FakeTelegramClient()
        self.clock = [_local(DAY1, "08:00")]
        self.store = NotificationStore(self.settings.state_path)
        self.service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            self.store,
            clock=lambda: self.clock[0],
        )

    async def asyncTearDown(self) -> None:
        await self.service.close()
        self.store.close()
        self.temp_dir.cleanup()

    @asynccontextmanager
    async def _isolated_env(
        self,
        name: str,
        *,
        provider=None,
        daily_search_limit: int = 10,
        rate_limit_max_queries: int = 10,
        rate_limit_window_minutes: int = 60,
    ):
        root = self.root / name
        root.mkdir(parents=True, exist_ok=True)
        settings = make_settings(
            root,
            daily_search_limit=daily_search_limit,
            rate_limit_max_queries=rate_limit_max_queries,
            rate_limit_window_minutes=rate_limit_window_minutes,
        )
        store = NotificationStore(settings.state_path)
        chosen_provider = provider if provider is not None else PlanEchoProvider()
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        clock = [_local(DAY1, "08:00")]
        service = TravelBotService(
            settings,
            chosen_provider,
            TransportRouter(
                {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
            ),
            store,
            clock=lambda: clock[0],
        )
        env = SimpleNamespace(
            settings=settings,
            store=store,
            provider=chosen_provider,
            line=line,
            telegram=telegram,
            clock=clock,
            service=service,
        )
        try:
            yield env
        finally:
            await service.close()
            store.close()

    async def test_AC_B1_B2_default_disabled_notify_lifecycle_and_persistence(
        self,
    ) -> None:
        self.clock[0] = _local(DAY1, "08:00")
        await _send_line(self.service, self.line, "U-a", "/help")
        status = await _send_line(self.service, self.line, "U-a", "/notify")
        assert status is not None
        self.assertEqual(status.text, "目前每日推播：關閉")

        # /notify without arguments never enters a pending time prompt.
        replies_before = len(self.line.reply_requests)
        ignored = await _send_line(self.service, self.line, "U-a", "09:00")
        self.assertIsNone(ignored)
        self.assertEqual(len(self.line.reply_requests), replies_before)
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(),
        )

        # Registered users with default settings are never pushed.
        for day, hhmm in (
            (DAY1, "08:59"),
            (DAY1, "09:00"),
            (DAY1, "12:00"),
            (DAY2, "09:00"),
        ):
            result = await _run_daily(self, day, hhmm)
            self.assertEqual(result.status, "no_due_users")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.line.push_requests, [])
        self.assertEqual(self.store.search_count(DAY1), 0)
        self.assertEqual(
            self.store.recent_search_count(self.clock[0], 60), 0
        )

        self.clock[0] = _local(DAY1, "08:00")
        confirmed = await _send_line(
            self.service, self.line, "U-a", "/notify 09:00"
        )
        assert confirmed is not None
        self.assertEqual(confirmed.text, "已開啟每日推播：每日 09:00。")
        setting = self.store.get_notify_setting("line:U-a")
        self.assertEqual(
            setting,
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=DAY1,
            ),
        )
        status = await _send_line(self.service, self.line, "U-a", "/notify")
        assert status is not None
        self.assertEqual(status.text, "目前每日推播：開啟（每日 09:00）")

        updated = await _send_line(
            self.service, self.line, "U-a", "/notify 21:30"
        )
        assert updated is not None
        self.assertEqual(updated.text, "已開啟每日推播：每日 21:30。")
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").daily_time, "21:30"
        )

        disabled = await _send_line(
            self.service, self.line, "U-a", "/notify off"
        )
        assert disabled is not None
        self.assertEqual(disabled.text, "已關閉每日推播。")
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(),
        )
        status = await _send_line(self.service, self.line, "U-a", "/notify")
        assert status is not None
        self.assertEqual(status.text, "目前每日推播：關閉")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(DAY1), 0)

        # LINE and Telegram keys stay independent even with the same raw id.
        await _send_line(self.service, self.line, "123", "/notify 21:30")
        telegram_set = await _send_telegram(
            self.service,
            self.settings,
            self.telegram,
            123,
            "/notify@mybot 09:00",
        )
        assert telegram_set is not None
        self.assertEqual(telegram_set.text, "已開啟每日推播：每日 09:00。")
        self.assertEqual(
            self.store.get_notify_setting("line:123").daily_time, "21:30"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123").daily_time,
            "09:00",
        )
        telegram_status = await _send_telegram(
            self.service, self.settings, self.telegram, 123, "/notify"
        )
        assert telegram_status is not None
        self.assertEqual(
            telegram_status.text, "目前每日推播：開啟（每日 09:00）"
        )
        telegram_off = await _send_telegram(
            self.service, self.settings, self.telegram, 123, "/notify off"
        )
        assert telegram_off is not None
        self.assertEqual(telegram_off.text, "已關閉每日推播。")
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:123").daily_time, "21:30"
        )

        # Settings survive a restart against the same SQLite file.
        self.clock[0] = _local(DAY2, "08:00")
        await self.service.close()
        self.store.close()
        self.store = NotificationStore(self.settings.state_path)
        self.service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            self.store,
            clock=lambda: self.clock[0],
        )
        status_after = await _send_line(
            self.service, self.line, "123", "/notify"
        )
        assert status_after is not None
        self.assertEqual(
            status_after.text, "目前每日推播：開啟（每日 21:30）"
        )

    async def test_AC_B3_invalid_inputs_pending_cancel_and_channel_isolation(
        self,
    ) -> None:
        await _send_line(self.service, self.line, "U-a", "/notify 09:00")
        baseline = self.store.get_notify_setting("line:U-a")
        invalid_inputs = (
            "/notify 9:00",
            "/notify 24:00",
            "/notify 23:60",
            "/notify 09:00:00",
            "/notify 0900",
            "/notify 09：00",
            "/notify abc",
            "/notify on",
            "/notify OFF",
            "/notify 09:00 extra",
            "/notify off extra",
        )
        for text in invalid_inputs:
            with self.subTest(text=text):
                reply = await _send_line(
                    self.service, self.line, "U-a", text
                )
                assert reply is not None
                self.assertEqual(reply.text, NOTIFY_USAGE_MESSAGE)
                self.assertNotIn("已開啟", reply.text)
                self.assertEqual(
                    self.store.get_notify_setting("line:U-a"), baseline
                )
                self.assertEqual(self.provider.plans, [])
                self.assertEqual(self.store.search_count(DAY1), 0)
                self.assertEqual(
                    self.store.recent_search_count(self.clock[0], 60), 0
                )

        # Unknown /notify does not create pending: plain text is ignored.
        await _send_line(self.service, self.line, "U-a", "/airlines add")
        status = await _send_line(self.service, self.line, "U-a", "/notify")
        assert status is not None
        self.assertEqual(status.text, "目前每日推播：開啟（每日 09:00）")
        ignored = await _send_line(self.service, self.line, "U-a", "CX")
        self.assertIsNone(ignored)
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-a").airlines
        )

        # Even an invalid /notify slash cancels an existing pending setting.
        await _send_line(self.service, self.line, "U-a", "/airlines add")
        error = await _send_line(
            self.service, self.line, "U-a", "/notify 9:00"
        )
        assert error is not None
        self.assertEqual(error.text, NOTIFY_USAGE_MESSAGE)
        ignored = await _send_line(self.service, self.line, "U-a", "CX")
        self.assertIsNone(ignored)
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-a").airlines
        )

        # Telegram pending is canceled by /notify@botname too.
        await _send_telegram(
            self.service, self.settings, self.telegram, 456, "/destination"
        )
        telegram_confirmed = await _send_telegram(
            self.service,
            self.settings,
            self.telegram,
            456,
            "/notify@mybot 21:30",
        )
        assert telegram_confirmed is not None
        self.assertEqual(
            telegram_confirmed.text, "已開啟每日推播：每日 21:30。"
        )
        ignored = await _send_telegram(
            self.service, self.settings, self.telegram, 456, "KIX"
        )
        self.assertIsNone(ignored)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )
        telegram_invalid = await _send_telegram(
            self.service, self.settings, self.telegram, 456, "/notify OFF"
        )
        assert telegram_invalid is not None
        self.assertEqual(
            telegram_invalid.text, TELEGRAM_NOTIFY_USAGE_MESSAGE
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:456").daily_time,
            "21:30",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").daily_time, "09:00"
        )

    async def test_AC_B4_B8_per_user_times_cache_and_task_a_format(
        self,
    ) -> None:
        self.provider.offers_count = 23
        self.provider.reverse_offers = True
        await _send_line(self.service, self.line, "U-a", "/notify 09:00")
        await _send_telegram(
            self.service, self.settings, self.telegram, 456, "/notify 21:30"
        )
        await _send_line(self.service, self.line, "U-c", "/help")

        early = await _run_daily(self, DAY1, "08:59")
        self.assertEqual(early.status, "no_due_users")
        result = await _run_daily(self, DAY1, "09:00")
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(DAY1), 1)
        self.assertEqual(
            [user for user, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(self.telegram.push_requests, [])

        _, line_messages = self.line.push_requests[0]
        self.assertEqual(len(line_messages), 4)
        self.assertTrue(
            all(isinstance(message, CarouselMessage) for message in line_messages)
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
        line_payloads = _message_objects(line_messages)
        self.assertEqual(len(line_payloads), 4)
        for payload in line_payloads:
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )
            serialized = json.dumps(payload, ensure_ascii=False)
            for forbidden in ("查價失敗", "部分日期", "⚠️"):
                self.assertNotIn(forbidden, serialized)

        for hhmm in ("09:01", "12:00"):
            repeated = await _run_daily(self, DAY1, hhmm)
            self.assertEqual(repeated.status, "no_due_users")
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 1)

        later = await _run_daily(self, DAY1, "21:30")
        self.assertEqual(later.status, "notified")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(DAY1), 1)
        self.assertEqual(
            [user for user, _ in self.telegram.push_requests], ["456"]
        )
        self.assertEqual(len(self.line.push_requests), 1)
        _, telegram_messages = self.telegram.push_requests[0]
        self.assertEqual(len(telegram_messages), 4)
        self.assertEqual(
            [len(message.offers) for message in telegram_messages],
            [5, 5, 5, 5],
        )
        telegram_payloads = message_payloads(telegram_messages)
        self.assertEqual(len(telegram_payloads), 4)
        for payload in telegram_payloads:
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertLessEqual(len(payload["text"]), 4096)
            self.assertEqual(
                payload["text"].count("✈️ 低價機票提醒"), 5
            )
            for forbidden in ("查價失敗", "部分日期", "⚠️"):
                self.assertNotIn(forbidden, payload["text"])
        self.assertNotIn(
            "U-c", [user for user, _ in self.line.push_requests]
        )

        next_day = await _run_daily(self, DAY2, "09:00")
        self.assertEqual(next_day.status, "notified")
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.store.search_count(DAY2), 1)
        self.assertEqual(
            [user for user, _ in self.line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(len(self.telegram.push_requests), 1)

    async def test_AC_B8_same_minute_shared_search_and_criteria_quota(
        self,
    ) -> None:
        await _send_line(self.service, self.line, "U-a", "/notify 09:00")
        await _send_line(self.service, self.line, "U-b", "/notify 09:00")
        await _send_line(self.service, self.line, "U-c", "/destination kix")
        await _send_line(self.service, self.line, "U-c", "/notify 09:00")
        await _send_telegram(
            self.service, self.settings, self.telegram, 123, "/notify 09:00"
        )

        result = await _run_daily(self, DAY1, "09:00")
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(
            [plan.destination for plan in self.provider.plans],
            ["FUK", "KIX"],
        )
        self.assertEqual(self.store.search_count(DAY1), 2)
        self.assertEqual(
            [user for user, _ in self.line.push_requests],
            ["U-a", "U-b", "U-c"],
        )
        self.assertEqual(
            self.line.push_requests[0][1], self.line.push_requests[1][1]
        )
        self.assertIn(
            "TPE ⇄ FUK",
            message_text_content(self.line.push_requests[0][1][0]),
        )
        self.assertIn(
            "TPE ⇄ KIX",
            message_text_content(self.line.push_requests[2][1][0]),
        )
        self.assertEqual(
            [user for user, _ in self.telegram.push_requests], ["123"]
        )

    async def test_AC_B5_no_catch_up_boundaries(self) -> None:
        # (a) Service misses 09:00 and starts at 09:05: no catch-up.
        async with self._isolated_env("catchup-a") as env:
            await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            late = await _run_daily(env, DAY1, "09:05")
            self.assertEqual(late.status, "no_due_users")
            self.assertEqual(env.line.push_requests, [])
            self.assertEqual(env.provider.plans, [])
            next_day = await _run_daily(env, DAY2, "09:00")
            self.assertEqual(next_day.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-a"]
            )

        # (b) Enabling after today's time passed: first push tomorrow.
        async with self._isolated_env("catchup-b") as env:
            env.clock[0] = _local(DAY1, "09:05")
            reply = await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            assert reply is not None
            self.assertEqual(reply.text, "已開啟每日推播：每日 09:00。")
            self.assertEqual(
                env.store.get_notify_setting("line:U-a").start_date, DAY2
            )
            same_day = await _run_daily(env, DAY1, "09:05")
            self.assertEqual(same_day.status, "no_due_users")
            next_day = await _run_daily(env, DAY2, "09:00")
            self.assertEqual(next_day.status, "notified")
            self.assertEqual(len(env.line.push_requests), 1)

        # (c) Enabling at exactly the target minute counts as already due.
        async with self._isolated_env("catchup-c") as env:
            env.clock[0] = _local(DAY1, "09:00")
            await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-a").start_date, DAY2
            )
            same_day = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(same_day.status, "no_due_users")
            self.assertEqual(env.line.push_requests, [])
            next_day = await _run_daily(env, DAY2, "09:00")
            self.assertEqual(next_day.status, "notified")
            self.assertEqual(len(env.line.push_requests), 1)

        # (d) Enabling before today's target still pushes today.
        async with self._isolated_env("catchup-d") as env:
            env.clock[0] = _local(DAY1, "08:59")
            await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-a").start_date, DAY1
            )
            today = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(today.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-a"]
            )

        # (e) Missed 09:00, changed to 10:00 at 09:30: pushes today at 10:00.
        async with self._isolated_env("catchup-e") as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            env.clock[0] = _local(DAY1, "09:30")
            await _send_line(
                env.service, env.line, "U-a", "/notify 10:00"
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-a").start_date, DAY1
            )
            today = await _run_daily(env, DAY1, "10:00")
            self.assertEqual(today.status, "notified")
            self.assertEqual(len(env.line.push_requests), 1)

        # (f) Already pushed at 09:00 then changed to 10:00: no same-day repeat.
        async with self._isolated_env("catchup-f") as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            first = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(first.status, "notified")
            env.clock[0] = _local(DAY1, "09:30")
            await _send_line(
                env.service, env.line, "U-a", "/notify 10:00"
            )
            same_day = await _run_daily(env, DAY1, "10:00")
            self.assertEqual(same_day.status, "no_due_users")
            self.assertEqual(len(env.line.push_requests), 1)
            next_day = await _run_daily(env, DAY2, "10:00")
            self.assertEqual(next_day.status, "notified")
            self.assertEqual(len(env.line.push_requests), 2)

        # (g) Disabled before the time: no push today or later.
        async with self._isolated_env("catchup-g") as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(
                env.service, env.line, "U-a", "/notify 09:00"
            )
            env.clock[0] = _local(DAY1, "08:30")
            await _send_line(
                env.service, env.line, "U-a", "/notify off"
            )
            today = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(today.status, "no_due_users")
            self.assertEqual(env.line.push_requests, [])
            self.assertEqual(env.provider.plans, [])

    async def test_AC_B7_restart_persistence_and_no_same_day_repeat(
        self,
    ) -> None:
        root = self.root / "restart-b7"
        root.mkdir()
        settings = make_settings(root)
        provider = PlanEchoProvider()
        clock = [_local(DAY1, "08:00")]
        stores: list[NotificationStore] = []
        services: list[TravelBotService] = []

        def open_service(line, telegram):
            store = NotificationStore(settings.state_path)
            stores.append(store)
            service = TravelBotService(
                settings,
                provider,
                TransportRouter(
                    {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
                ),
                store,
                clock=lambda: clock[0],
            )
            services.append(service)
            return store, service

        try:
            line1 = FakeLineClient()
            store1, service1 = open_service(line1, FakeTelegramClient())
            await _send_line(service1, line1, "U-a", "/notify 09:00")
            await service1.close()
            store1.close()

            # (c) Restart before 09:00 keeps the setting and pushes at 09:00.
            clock[0] = _local(DAY1, "08:50")
            line2 = FakeLineClient()
            store2, service2 = open_service(line2, FakeTelegramClient())
            status = await _send_line(service2, line2, "U-a", "/notify")
            assert status is not None
            self.assertEqual(status.text, "目前每日推播：開啟（每日 09:00）")
            clock[0] = _local(DAY1, "09:00")
            first = await service2.run_daily_search(clock[0])
            self.assertEqual(first.status, "notified")
            self.assertEqual(len(line2.push_requests), 1)
            await service2.close()
            store2.close()

            # (b) Restart after 09:00 does not push again on the same day.
            clock[0] = _local(DAY1, "09:05")
            line3 = FakeLineClient()
            store3, service3 = open_service(line3, FakeTelegramClient())
            repeated = await service3.run_daily_search(clock[0])
            self.assertEqual(repeated.status, "no_due_users")
            self.assertEqual(line3.push_requests, [])
            self.assertEqual(len(provider.plans), 1)
            next_day_early = await service3.run_daily_search(
                _local(DAY2, "08:59")
            )
            self.assertEqual(next_day_early.status, "no_due_users")
            clock[0] = _local(DAY2, "09:00")
            next_day = await service3.run_daily_search(clock[0])
            self.assertEqual(next_day.status, "notified")
            self.assertEqual(len(line3.push_requests), 1)
            self.assertEqual(len(provider.plans), 2)
        finally:
            for service in services:
                await service.close()
            for store in stores:
                store.close()

    async def test_AC_B6_B13_reset_and_unreset_same_day_rules(self) -> None:
        async with self._isolated_env("reset-b13") as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(env.service, env.line, "U-a", "/destination kix")
            await _send_line(
                env.service,
                env.line,
                "U-a",
                "/dates 2027-02-08 2027-02-14",
            )
            await _send_line(
                env.service, env.line, "U-a", "/airlines toggle BR"
            )
            await _send_line(env.service, env.line, "U-a", "/notify 09:00")
            await _send_line(env.service, env.line, "U-b", "/destination nrt")
            await _send_line(env.service, env.line, "U-b", "/notify 09:00")
            await _send_line(env.service, env.line, "U-c", "/notify 09:00")

            first = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(first.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests],
                ["U-a", "U-b", "U-c"],
            )

            env.clock[0] = _local(DAY1, "09:30")
            reset_reply = await _send_line(
                env.service, env.line, "U-a", "/reset"
            )
            assert reset_reply is not None
            self.assertEqual(
                reset_reply.text,
                "已重設個人設定。\n"
                "目的地：FUK\n"
                "出發日期：2026-12-22\n"
                "回程日期：2026-12-29\n"
                "每日推播：已關閉",
            )
            self.assertNotIn("天", reset_reply.text)
            self.assertEqual(
                env.store.get_user_search_settings("line:U-a"),
                UserSearchSettings(),
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-a"),
                UserNotifySettings(),
            )
            self.assertIsNone(
                env.store.get_daily_push_state("line:U-a", DAY1)
            )
            # Other users are unaffected by another user's /reset.
            self.assertTrue(
                env.store.get_notify_setting("line:U-b").enabled
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-b", DAY1), "notified"
            )
            status_after_reset = await _send_line(
                env.service, env.line, "U-a", "/notify"
            )
            assert status_after_reset is not None
            self.assertEqual(status_after_reset.text, "目前每日推播：關閉")

            # /reset then reopening a future time pushes again the same day.
            await _send_line(
                env.service, env.line, "U-a", "/notify 12:00"
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-a").start_date, DAY1
            )

            # Without /reset, off/on or changing time never repeats same day.
            await _send_line(
                env.service, env.line, "U-b", "/notify off"
            )
            await _send_line(
                env.service, env.line, "U-b", "/notify 12:00"
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-b").start_date, DAY1
            )

            # /reset then enabling an already-passed time waits until tomorrow.
            await _send_line(env.service, env.line, "U-c", "/reset")
            await _send_line(
                env.service, env.line, "U-c", "/notify 08:00"
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-c").start_date, DAY2
            )

            same_afternoon = await _run_daily(env, DAY1, "12:00")
            self.assertEqual(same_afternoon.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests],
                ["U-a", "U-b", "U-c", "U-a"],
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-b", DAY1), "notified"
            )

            next_morning = await _run_daily(env, DAY2, "08:00")
            self.assertEqual(next_morning.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests],
                ["U-a", "U-b", "U-c", "U-a", "U-c"],
            )

            next_afternoon = await _run_daily(env, DAY2, "12:00")
            self.assertEqual(next_afternoon.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests],
                ["U-a", "U-b", "U-c", "U-a", "U-c", "U-a", "U-b"],
            )

    async def test_AC_B12_unfollow_stops_push_keeps_setting_and_refollow(
        self,
    ) -> None:
        async with self._isolated_env("unfollow") as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(env.service, env.line, "U-a", "/notify 09:00")
            await _send_line(env.service, env.line, "U-b", "/notify 09:00")

            await _send_unfollow(env.service, "U-a")
            self.assertEqual(
                env.store.list_recipients(), (("line", "U-b"),)
            )
            self.assertEqual(
                env.store.get_notify_setting("line:U-a").daily_time, "09:00"
            )

            first = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(first.status, "notified")
            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-b"]
            )

            # Re-follow after 09:00 restores the setting, does not catch up.
            env.clock[0] = _local(DAY1, "10:00")
            welcome = await _send_follow(env.service, env.line, "U-a")
            assert welcome is not None
            self.assertIn("/notify", welcome.text)
            self.assertIn(("line", "U-a"), env.store.list_recipients())
            status = await _send_line(env.service, env.line, "U-a", "/notify")
            assert status is not None
            self.assertEqual(status.text, "目前每日推播：開啟（每日 09:00）")
            same_day_late = await _run_daily(env, DAY1, "10:00")
            self.assertEqual(same_day_late.status, "no_due_users")
            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-b"]
            )

            next_day = await _run_daily(env, DAY2, "09:00")
            self.assertEqual(next_day.status, "notified")
            # Re-follow registers U-a at the end of the recipient list.
            self.assertEqual(
                [user for user, _ in env.line.push_requests],
                ["U-b", "U-b", "U-a"],
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-a", DAY2), "notified"
            )

    async def test_AC_B12_inflight_unfollow_and_reset_skip_stale_push(
        self,
    ) -> None:
        provider = BlockingPlanProvider()
        async with self._isolated_env("race", provider=provider) as env:
            env.clock[0] = _local(DAY1, "08:00")
            for user_id in ("U-a", "U-b", "U-c"):
                await _send_line(
                    env.service,
                    env.line,
                    user_id,
                    "/notify 09:00",
                )
            env.clock[0] = _local(DAY1, "09:00")
            claimed = await env.service.tick_due_notifications(env.clock[0])
            self.assertEqual(claimed.status, "claimed")
            self.assertEqual(claimed.matches, 3)
            await asyncio.wait_for(provider.started.wait(), timeout=2)
            tasks = tuple(env.service._background_tasks)
            self.assertEqual(len(tasks), 1)

            await _send_unfollow(env.service, "U-a")
            await _send_line(env.service, env.line, "U-b", "/reset")
            provider.release.set()
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=2
            )

            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-c"]
            )
            self.assertIsNone(
                env.store.get_daily_push_state("line:U-a", DAY1)
            )
            self.assertIsNone(
                env.store.get_daily_push_state("line:U-b", DAY1)
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-c", DAY1),
                "notified",
            )

    async def test_AC_B9_daily_push_bypasses_short_rate_limit_quota_isolated(
        self,
    ) -> None:
        async with self._isolated_env(
            "quota",
            daily_search_limit=2,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        ) as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(env.service, env.line, "U-a", "/notify 09:00")
            await _send_line(env.service, env.line, "U-b", "/destination kix")
            await _send_line(env.service, env.line, "U-b", "/notify 09:00")

            # Spend one provider search (and fill the short rate window)
            # before the 09:00 pushes.
            env.clock[0] = _local(DAY1, "08:30")
            early = await env.service.search(
                manual=True,
                criteria=SearchCriteria(
                    origin="TPE",
                    destination="BKK",
                    date_start=date(2026, 12, 22),
                    date_end=date(2026, 12, 29),
                    airlines=env.settings.airlines,
                ),
            )
            self.assertEqual(early.status, "results")
            self.assertEqual(env.store.search_count(DAY1), 1)
            self.assertEqual(
                env.store.recent_search_count(env.clock[0], 60), 1
            )

            day1 = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(day1.status, "notified_partial")
            self.assertEqual(
                [plan.destination for plan in env.provider.plans],
                ["BKK", "FUK"],
            )
            self.assertEqual(env.store.search_count(DAY1), 2)
            self.assertEqual(
                env.store.recent_search_count(env.clock[0], 60), 2
            )
            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-a"]
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-a", DAY1), "notified"
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-b", DAY1),
                "quota_exhausted",
            )

            # Daily quota resets on the new local day and both groups push.
            day2 = await _run_daily(env, DAY2, "09:00")
            self.assertEqual(day2.status, "notified")
            self.assertEqual(env.store.search_count(DAY2), 2)
            self.assertEqual(len(env.provider.plans), 4)
            self.assertEqual(
                [user for user, _ in env.line.push_requests],
                ["U-a", "U-a", "U-b"],
            )

    async def test_AC_B9_provider_error_and_no_results_groups_isolated(
        self,
    ) -> None:
        provider = PlanEchoProvider(
            fail_destinations=("KIX",),
            no_result_destinations=("NRT",),
        )
        async with self._isolated_env("failures", provider=provider) as env:
            env.clock[0] = _local(DAY1, "08:00")
            await _send_line(env.service, env.line, "U-a", "/destination kix")
            await _send_line(env.service, env.line, "U-a", "/notify 09:00")
            await _send_line(env.service, env.line, "U-b", "/destination nrt")
            await _send_line(env.service, env.line, "U-b", "/notify 09:00")
            await _send_line(env.service, env.line, "U-c", "/notify 09:00")

            result = await _run_daily(env, DAY1, "09:00")
            self.assertEqual(result.status, "notified_partial")
            self.assertEqual(len(env.provider.plans), 3)
            self.assertEqual(
                [user for user, _ in env.line.push_requests], ["U-c"]
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-a", DAY1),
                "provider_error",
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-b", DAY1),
                "no_matches",
            )
            self.assertEqual(
                env.store.get_daily_push_state("line:U-c", DAY1), "notified"
            )
            self.assertEqual(env.store.search_count(DAY1), 3)

    async def test_AC_B10_welcome_help_quick_reply_and_notify_payloads(
        self,
    ) -> None:
        async with self._isolated_env("welcome") as env:
            welcome = await _send_follow(env.service, env.line, "U-a")
            assert welcome is not None
            for command in (
                "/query",
                "/destination",
                "/airlines",
                "/dates",
                "/notify",
                "/reset",
            ):
                self.assertIn(command, welcome.text)
            self.assertIn("HH:MM", welcome.text)
            self.assertIn("off", welcome.text)
            self.assertNotIn("/days", welcome.text)
            payload = _message_objects(env.line.reply_requests[-1][1])[0]
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )

            status = await _send_line(
                env.service, env.line, "U-a", "/notify"
            )
            assert status is not None
            payload = _message_objects(env.line.reply_requests[-1][1])[0]
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )

            telegram_welcome = await _send_telegram(
                env.service, env.settings, env.telegram, 123, "/start"
            )
            assert telegram_welcome is not None
            self.assertIn("歡迎", telegram_welcome.text)
            self.assertIn("/notify", telegram_welcome.text)
            self.assertIn("HH:MM", telegram_welcome.text)
            self.assertIn("off", telegram_welcome.text)

            # LINE /query continues to work with notify disabled.
            await _send_line(env.service, env.line, "U-a", "/query")
            self.assertEqual(
                env.line.reply_requests[-1][1][0].text,
                QUERY_IN_PROGRESS_MESSAGE,
            )
            while not env.line.push_requests:
                await asyncio.sleep(0)
            self.assertEqual(len(env.provider.plans), 1)


if __name__ == "__main__":
    unittest.main()
