from __future__ import annotations

import asyncio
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
    make_date_result,
    make_offer,
    make_settings,
)
from travelbot.api import _line_event_to_inbound
from travelbot.bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportRouter,
    channel_key,
)
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.telegram import (
    TELEGRAM_MAX_TEXT_CHARS,
    HttpTelegramClient,
    TelegramApiError,
    TelegramPoller,
    compose_telegram,
    message_payloads,
    normalize_update,
)
from travelbot.models import SearchOutcome, UserSearchSettings
from travelbot.service import QUERY_IN_PROGRESS_MESSAGE, TravelBotService
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def make_outcome(offers) -> SearchOutcome:
    return SearchOutcome(status="results", offers=tuple(offers))


class RecipientAndKeyTests(unittest.TestCase):
    def test_channel_key_qualifies_and_roundtrips(self) -> None:
        self.assertEqual(channel_key("line", "U123"), "line:U123")
        self.assertEqual(channel_key("telegram", "123"), "telegram:123")
        self.assertEqual(Recipient("line", "123").key, "line:123")
        self.assertEqual(Recipient("telegram", "123").key, "telegram:123")
        self.assertNotEqual(
            Recipient("line", "123").key, Recipient("telegram", "123").key
        )


class TelegramRenderTests(unittest.TestCase):
    def test_compose_caps_offers_at_eight(self) -> None:
        offers = [
            make_offer(
                departure_date=date(2027, 2, 8 + i),
                return_date=date(2027, 2, 13 + i),
            )
            for i in range(12)
        ]
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        self.assertEqual(len(messages[0].offers), 8)

    def test_compose_returns_empty_for_non_results(self) -> None:
        self.assertEqual(compose_telegram(SearchOutcome(status="no_results")), ())
        self.assertEqual(compose_telegram(SearchOutcome(status="error")), ())

    def test_status_message_renders_plain_text_without_keyboard(self) -> None:
        payloads = message_payloads((StatusMessage("查詢中"),))
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["text"], "查詢中")
        self.assertNotIn("reply_markup", payloads[0])
        self.assertNotIn("flex", payloads[0])

    def test_carousel_renders_text_and_url_buttons_not_flex(self) -> None:
        offers = (
            make_offer(),
            make_offer(
                departure_date=date(2027, 2, 9),
                return_date=date(2027, 2, 14),
                total_price_twd=15000,
            ),
        )
        message = compose_telegram(make_outcome(offers))[0]
        payload = message_payloads((message,))[0]
        self.assertIn("text", payload)
        self.assertNotIn("flex", payload)
        self.assertIn("TPE ⇄ FUK", payload["text"])
        self.assertIn("NT$16,780", payload["text"])
        keyboard = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(keyboard), 2)
        for row, offer in zip(keyboard, offers):
            self.assertEqual(row[0]["url"], offer.booking_url)
            self.assertIn(offer.departure_date.isoformat(), row[0]["text"])

    def test_oversized_url_drops_offers_to_fit_4096_chars(self) -> None:
        offers = (
            make_offer(booking_url="https://example.com/" + "x" * 10000),
            make_offer(
                departure_date=date(2027, 2, 9),
                return_date=date(2027, 2, 14),
            ),
        )
        message = compose_telegram(make_outcome(offers))[0]
        # The oversized-URL offer cannot fit; only the short one remains.
        self.assertEqual(len(message.offers), 1)
        self.assertEqual(message.offers[0].departure_date, date(2027, 2, 9))

    def test_empty_messages_raise(self) -> None:
        with self.assertRaises(TelegramApiError):
            message_payloads(())

    def test_text_over_4096_is_truncated(self) -> None:
        long_text = "x" * (TELEGRAM_MAX_TEXT_CHARS + 100)
        payload = message_payloads((StatusMessage(long_text),))[0]
        self.assertEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)

    def test_all_offers_oversized_returns_warning_status(self) -> None:
        offers = (
            make_offer(booking_url="https://example.com/" + "x" * 10000),
            make_offer(
                departure_date=date(2027, 2, 9),
                return_date=date(2027, 2, 14),
                booking_url="https://example.com/" + "y" * 10000,
            ),
        )
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertIn("已略過", messages[0].text)


class InboundNormalizationParityTests(unittest.TestCase):
    def test_line_and_telegram_produce_same_inbound_shape(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name),
            line_allowed_user_ids=("U123",),
            telegram_allowed_chat_ids=("123",),
        )
        store = NotificationStore(":memory:")
        try:
            line_event = _line_event_to_inbound(
                {
                    "type": "message",
                    "webhookEventId": "e1",
                    "replyToken": "rt",
                    "source": {"type": "user", "userId": "U123"},
                    "message": {"id": "m1", "type": "text", "text": "/目的地 kix"},
                },
                settings,
                store,
            )
            tg_event = normalize_update(
                {
                    "update_id": 1,
                    "message": {"chat": {"id": 123}, "text": "/目的地 kix"},
                },
                settings,
            )
            self.assertIsNotNone(line_event)
            self.assertIsNotNone(tg_event)
            assert line_event is not None and tg_event is not None
            self.assertEqual(line_event.kind, "message")
            self.assertEqual(tg_event.kind, "message")
            self.assertEqual(line_event.text, "/目的地 kix")
            self.assertEqual(tg_event.text, "/目的地 kix")
            self.assertEqual(line_event.recipient.channel, LINE_CHANNEL)
            self.assertEqual(tg_event.recipient.channel, TELEGRAM_CHANNEL)
        finally:
            store.close()
            temp_dir.cleanup()


class TelegramNormalizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name),
            telegram_allowed_chat_ids=("123", "456"),
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _update(self, *, text: str, chat_id=123) -> dict:
        return {"update_id": 1, "message": {"chat": {"id": chat_id}, "text": text}}

    def test_start_normalizes_to_welcome(self) -> None:
        event = normalize_update(self._update(text="/start"), self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "welcome")
        self.assertEqual(event.recipient, Recipient("telegram", "123"))
        self.assertEqual(event.target.channel, TELEGRAM_CHANNEL)
        self.assertEqual(event.target.key, "123")

    def test_slash_command_normalizes_to_message(self) -> None:
        event = normalize_update(self._update(text="/查詢"), self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "message")
        self.assertEqual(event.text, "/查詢")

    def test_non_text_message_is_ignored(self) -> None:
        update = {"update_id": 1, "message": {"chat": {"id": 123}, "photo": []}}
        self.assertIsNone(normalize_update(update, self.settings))

    def test_non_allowlisted_chat_is_ignored(self) -> None:
        self.assertIsNone(
            normalize_update(self._update(text="/查詢", chat_id=999), self.settings)
        )

    def test_non_message_update_is_ignored(self) -> None:
        self.assertIsNone(
            normalize_update({"update_id": 1, "edited_message": {}}, self.settings)
        )

    def test_empty_or_whitespace_text_is_ignored(self) -> None:
        for text in ("", "   ", "\n\t"):
            with self.subTest(text=text):
                self.assertIsNone(
                    normalize_update(self._update(text=text), self.settings)
                )

    def test_chat_id_is_normalized_to_string(self) -> None:
        event = normalize_update(self._update(text="/查詢", chat_id=123), self.settings)
        assert event is not None
        self.assertEqual(event.recipient.user_id, "123")


class TelegramClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_without_token(self) -> None:
        client = HttpTelegramClient("")
        self.assertFalse(client.configured)
        await client.close()

    async def test_push_sends_send_message_payload(self) -> None:
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return httpx.Response(200, json={"ok": True})

        client = HttpTelegramClient("test-token", transport=httpx.MockTransport(handler))
        try:
            await client.push("123", (StatusMessage("查詢中"),))
        finally:
            await client.close()
        self.assertEqual(sent, ["/bottest-token/sendMessage"])


class FakeUpdatesClient:
    def __init__(self, batches: list[list[dict]]) -> None:
        self.batches = list(batches)
        self.calls: list[int] = []

    async def get_updates(self, offset: int, timeout: int = 50) -> list[dict]:
        self.calls.append(offset)
        # Yield to the event loop so the poller's dispatch tasks can run.
        await asyncio.sleep(0)
        if self.batches:
            return self.batches.pop(0)
        return []


class FakeService:
    def __init__(self) -> None:
        self.events: list[InboundEvent] = []
        self.dispatched = asyncio.Event()

    async def handle_inbound(self, event: InboundEvent) -> None:
        self.events.append(event)
        self.dispatched.set()


class TelegramPollerTests(unittest.IsolatedAsyncioTestCase):
    async def test_polls_dispatches_and_persists_offset(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name), telegram_allowed_chat_ids=("123",)
        )
        store = NotificationStore(":memory:")
        service = FakeService()
        client = FakeUpdatesClient(
            [
                [
                    {
                        "update_id": 10,
                        "message": {"chat": {"id": 123}, "text": "/查詢"},
                    }
                ]
            ]
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            await poller.start()
            await asyncio.wait_for(service.dispatched.wait(), timeout=1)
            self.assertEqual(store.get_telegram_offset(), 11)
            self.assertEqual([event.text for event in service.events], ["/查詢"])
            self.assertEqual(client.calls[0], 0)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_restores_offset_on_start(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name), telegram_allowed_chat_ids=("123",)
        )
        store = NotificationStore(":memory:")
        store.save_telegram_offset(10, NOW)
        service = FakeService()
        client = FakeUpdatesClient([])
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            await poller.start()
            for _ in range(100):
                if client.calls:
                    break
                await asyncio.sleep(0)
            self.assertEqual(client.calls[0], 10)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()


class TransportRouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_routes_reply_push_and_compose_by_channel(self) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        router = TransportRouter({LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram})
        self.assertEqual(set(router.channels), {LINE_CHANNEL, TELEGRAM_CHANNEL})
        self.assertTrue(router.configured(LINE_CHANNEL))
        self.assertTrue(router.configured(TELEGRAM_CHANNEL))
        self.assertFalse(router.configured("unknown"))

        await router.reply(
            ReplyTarget("tok", channel=LINE_CHANNEL), (StatusMessage("hi"),)
        )
        await router.reply(
            ReplyTarget("123", channel=TELEGRAM_CHANNEL), (StatusMessage("hi"),)
        )
        self.assertEqual(line.replies[0][0], "tok")
        self.assertEqual(telegram.replies[0][0], "123")

        await router.push(Recipient(LINE_CHANNEL, "U-a"), (StatusMessage("hi"),))
        await router.push(Recipient(TELEGRAM_CHANNEL, "123"), (StatusMessage("hi"),))
        self.assertEqual(line.pushes[0][0], "U-a")
        self.assertEqual(telegram.pushes[0][0], "123")

    async def test_close_closes_all_transports(self) -> None:
        closed: list[str] = []

        class Closable(FakeTelegramClient):
            async def close(self) -> None:
                closed.append("telegram")

        class ClosableLine(FakeLineClient):
            async def close(self) -> None:
                closed.append("line")

        router = TransportRouter(
            {LINE_CHANNEL: ClosableLine(), TELEGRAM_CHANNEL: Closable()}
        )
        await router.close()
        self.assertEqual(sorted(closed), ["line", "telegram"])


class MultiChannelDailyPushTests(unittest.IsolatedAsyncioTestCase):
    async def _make_service(self, *, line_ids, chat_ids, daily_search_limit=10):
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name),
            line_allowed_user_ids=line_ids,
            telegram_bot_token="test-token",
            telegram_allowed_chat_ids=chat_ids,
            daily_search_limit=daily_search_limit,
        )
        store = NotificationStore(":memory:")
        for key in (*(f"line:{uid}" for uid in line_ids), *(f"telegram:{cid}" for cid in chat_ids)):
            store.save_user_search_settings(
                key,
                UserSearchSettings(
                    date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
                ),
                NOW,
            )
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        router = TransportRouter({LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram})
        service = TravelBotService(settings, provider, router, store, clock=lambda: NOW)
        return service, provider, line, telegram, store, temp_dir

    async def test_AC9_daily_push_reaches_both_channels(self) -> None:
        service, provider, line, telegram, store, temp_dir = await self._make_service(
            line_ids=("U-a",), chat_ids=("123",)
        )
        try:
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, "notified")
            self.assertEqual(len(provider.plans), 1)
            self.assertEqual([r for r, _ in line.push_requests], ["U-a"])
            self.assertEqual([r for r, _ in telegram.push_requests], ["123"])
            self.assertIsInstance(line.push_requests[0][1][0], CarouselMessage)
            self.assertIsInstance(telegram.push_requests[0][1][0], CarouselMessage)
        finally:
            store.close()
            temp_dir.cleanup()

    async def test_AC10_shared_cache_across_channels_single_provider_call(self) -> None:
        service, provider, line, telegram, store, temp_dir = await self._make_service(
            line_ids=("U-a",), chat_ids=("123",)
        )
        try:
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, "notified")
            self.assertEqual(len(provider.plans), 1)
            self.assertEqual(store.search_count(NOW.date()), 1)
            self.assertEqual(len(line.push_requests), 1)
            self.assertEqual(len(telegram.push_requests), 1)
        finally:
            store.close()
            temp_dir.cleanup()

    async def test_channel_unconfigured_skips_telegram_recipients(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name),
            line_allowed_user_ids=("U-a",),
            telegram_bot_token="",  # Telegram not configured
            telegram_allowed_chat_ids=("123",),
        )
        store = NotificationStore(":memory:")
        store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)),
            NOW,
        )
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )
        line = FakeLineClient()
        telegram = FakeTelegramClient(configured=False)
        router = TransportRouter({LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram})
        service = TravelBotService(settings, provider, router, store, clock=lambda: NOW)
        try:
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, "notified")
            self.assertEqual([r for r, _ in line.push_requests], ["U-a"])
            self.assertEqual(telegram.push_requests, [])
        finally:
            store.close()
            temp_dir.cleanup()


class TelegramEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_poller_dispatches_query_to_service_and_pushes_result(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name),
            telegram_bot_token="tok",
            telegram_allowed_chat_ids=("123",),
        )
        store = NotificationStore(":memory:")
        store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)),
            NOW,
        )
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )
        telegram = FakeTelegramClient()
        router = TransportRouter({TELEGRAM_CHANNEL: telegram})
        service = TravelBotService(settings, provider, router, store, clock=lambda: NOW)
        client = FakeUpdatesClient(
            [[{"update_id": 5, "message": {"chat": {"id": 123}, "text": "/查詢"}}]]
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            await poller.start()
            await asyncio.wait_for(telegram.push_event.wait(), timeout=2)
            self.assertEqual(len(telegram.reply_requests), 1)
            self.assertEqual(
                telegram.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
            )
            self.assertEqual(len(telegram.push_requests), 1)
            self.assertIsInstance(telegram.push_requests[0][1][0], CarouselMessage)
            self.assertEqual(store.get_telegram_offset(), 6)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
