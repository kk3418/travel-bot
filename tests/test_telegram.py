from __future__ import annotations

import asyncio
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
from travelbot.bot.commands import (
    TELEGRAM_DATE_USAGE_MESSAGE,
    TELEGRAM_DESTINATION_USAGE_MESSAGE,
    TELEGRAM_INVALID_TRIP_DAYS_MESSAGE,
    TELEGRAM_QUERY_USAGE_MESSAGE,
    TELEGRAM_RESET_USAGE_MESSAGE,
)
from travelbot.bot.line import _message_objects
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
        self.assertNotIn("parse_mode", payloads[0])

    def test_AC7_carousel_renders_html_summary_collapsed_details_and_url_buttons(self) -> None:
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
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertNotIn("flex", payload)
        text = payload["text"]
        self.assertIn("<blockquote expandable>", text)
        self.assertEqual(text.count("<blockquote expandable>"), 2)
        # Compact summary outside the collapsed block.
        self.assertIn("2027-02-08｜台灣虎航｜來回總價 NT$16,780", text)
        self.assertIn("2027-02-09｜台灣虎航｜來回總價 NT$15,000", text)
        # Route and full details are inside the expandable blockquote.
        for detail in ("TPE ⇄ FUK", "去程 08:30–12:00（3 小時 30 分）", "回程 2027-02-13"):
            self.assertIn(detail, text)
        # Raw booking URL is no longer in the message body.
        for offer in offers:
            self.assertNotIn(offer.booking_url, text)
        keyboard = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(keyboard), 1)
        self.assertEqual(len(keyboard[0]), 2)
        for button, offer in zip(keyboard[0], offers):
            self.assertEqual(button["url"], offer.booking_url)
            self.assertEqual(
                button["text"], f"查看 {offer.departure_date.isoformat()} 航班"
            )

    def test_AC7_failed_dates_annotation_stays_outside_blockquotes(self) -> None:
        message = CarouselMessage(
            offers=(make_offer(),),
            failed_dates=(date(2027, 2, 10), date(2027, 2, 11)),
        )
        payload = message_payloads((message,))[0]
        text = payload["text"]
        self.assertTrue(text.endswith("⚠️ 部分日期查價失敗（2 天）"))
        self.assertIn("</blockquote>\n\n⚠️ 部分日期查價失敗（2 天）", text)

    def test_AC8_inline_keyboard_groups_buttons_two_per_row(self) -> None:
        for count, expected_rows in (
            (1, [1]),
            (2, [2]),
            (5, [2, 2, 1]),
            (8, [2, 2, 2, 2]),
        ):
            with self.subTest(count=count):
                offers = tuple(
                    make_offer(
                        departure_date=date(2027, 2, 8 + index),
                        return_date=date(2027, 2, 13 + index),
                    )
                    for index in range(count)
                )
                message = compose_telegram(make_outcome(offers))[0]
                payload = message_payloads((message,))[0]
                rows = payload["reply_markup"]["inline_keyboard"]
                self.assertEqual([len(row) for row in rows], expected_rows)
                flat = [button for row in rows for button in row]
                self.assertEqual(
                    [button["url"] for button in flat],
                    [offer.booking_url for offer in offers],
                )
                self.assertTrue(all(row for row in rows))

    def test_AC9_dynamic_text_is_html_escaped(self) -> None:
        offer = make_offer(airline='Air & <Fun> "Quoted"')
        message = compose_telegram(make_outcome((offer,)))[0]
        payload = message_payloads((message,))[0]
        text = payload["text"]
        self.assertIn('Air &amp; &lt;Fun&gt; &quot;Quoted&quot;', text)
        self.assertNotIn("<Fun>", text)

    def test_AC10_large_html_drops_tail_offers_to_stay_within_limit(self) -> None:
        offers = tuple(
            make_offer(
                departure_date=date(2027, 2, 8 + index),
                return_date=date(2027, 2, 13 + index),
                airline="航" * 1400,
            )
            for index in range(4)
        )
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        payload = message_payloads(messages)[0]
        self.assertLessEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)
        self.assertLess(len(messages[0].offers), 4)
        self.assertGreaterEqual(len(messages[0].offers), 1)

    def test_AC10_direct_oversized_html_carousel_is_rejected_not_truncated(self) -> None:
        oversized = CarouselMessage(offers=(make_offer(airline="航" * 5000),))
        with self.assertRaises(TelegramApiError):
            message_payloads((oversized,))

    def test_AC10_all_html_oversized_offers_returns_warning_status(self) -> None:
        offers = (make_offer(airline="航" * 5000),)
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertIn("已略過", messages[0].text)
        payload = message_payloads(messages)[0]
        self.assertNotIn("parse_mode", payload)
        self.assertLessEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)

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


class TelegramCommandFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name),
            line_allowed_user_ids=("U-1",),
            telegram_bot_token="test-token",
            telegram_allowed_chat_ids=("123",),
        )
        self.store = NotificationStore(":memory:")
        self.provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )
        self.line = FakeLineClient()
        self.telegram = FakeTelegramClient()
        router = TransportRouter(
            {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
        )
        self.service = TravelBotService(
            self.settings, self.provider, router, self.store, clock=lambda: NOW
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def _telegram_event(self, text: str = "", *, kind: str = "message") -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, "123"),
            target=ReplyTarget("123", channel=TELEGRAM_CHANNEL),
            kind=kind,
            text=text,
        )

    def _line_event(self, text: str = "", *, kind: str = "message") -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(LINE_CHANNEL, "U-1"),
            target=ReplyTarget("line-reply", channel=LINE_CHANNEL),
            kind=kind,
            text=text,
        )

    async def test_AC1_telegram_english_setting_commands_match_line_semantics(
        self,
    ) -> None:
        await self.service.handle_inbound(self._telegram_event("/destination kix"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination, "KIX"
        )
        self.assertIn("KIX", self.telegram.replies[-1][1].text)

        await self.service.handle_inbound(self._telegram_event("/destination"))
        self.assertIn("KIX", self.telegram.replies[-1][1].text)

        await self.service.handle_inbound(self._telegram_event("/days 8"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").trip_days, 8
        )
        self.assertIn("8 天", self.telegram.replies[-1][1].text)

        await self.service.handle_inbound(self._telegram_event("/days"))
        self.assertIn("8 天", self.telegram.replies[-1][1].text)

        await self.service.handle_inbound(
            self._telegram_event("/dates 2027-02-08 2027-02-21")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 21)),
        )
        self.assertIn("14 天", self.telegram.replies[-1][1].text)

        await self.service.handle_inbound(self._telegram_event("/dates"))
        self.assertIn("2027-02-08", self.telegram.replies[-1][1].text)
        self.assertIn("2027-02-21", self.telegram.replies[-1][1].text)

        await self.service.handle_inbound(self._telegram_event("/reset"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        reset_text = self.telegram.replies[-1][1].text
        self.assertIn("FUK", reset_text)
        self.assertIn("6 天", reset_text)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC1_group_command_suffix_is_accepted_for_telegram(self) -> None:
        await self.service.handle_inbound(
            self._telegram_event("/destination@mybot kix")
        )
        await self.service.handle_inbound(self._telegram_event("/days@mybot 8"))
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(settings.destination, "KIX")
        self.assertEqual(settings.trip_days, 8)

    async def test_AC4_telegram_start_welcome_lists_english_commands_only(
        self,
    ) -> None:
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        text = self.telegram.replies[-1][1].text
        self.assertIn("歡迎", text)
        self.assertIn("TPE ⇄ FUK", text)
        for command in ("/query", "/destination", "/days", "/dates", "/reset"):
            self.assertIn(command, text)
        for chinese in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertNotIn(chinese, text)

        await self.service.handle_inbound(self._line_event(kind="welcome"))
        line_text = self.line.replies[-1][1].text
        self.assertIn("歡迎", line_text)
        for command in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertIn(command, line_text)
        self.assertNotIn("/query", line_text)

    async def test_AC5_telegram_malformed_commands_reply_with_english_usage_only(
        self,
    ) -> None:
        cases = (
            ("/query 8", TELEGRAM_QUERY_USAGE_MESSAGE),
            ("/reset 8", TELEGRAM_RESET_USAGE_MESSAGE),
            ("/destination FUK extra", TELEGRAM_DESTINATION_USAGE_MESSAGE),
            ("/days 1", TELEGRAM_INVALID_TRIP_DAYS_MESSAGE),
            ("/days abc", TELEGRAM_INVALID_TRIP_DAYS_MESSAGE),
            ("/days 8 9", TELEGRAM_INVALID_TRIP_DAYS_MESSAGE),
            ("/dates 2027-02-08", TELEGRAM_DATE_USAGE_MESSAGE),
            (
                "/dates 2027-02-08 2027-02-21 extra",
                TELEGRAM_DATE_USAGE_MESSAGE,
            ),
            ("/dates 2027-2-8 2027-02-21", "日期格式需為 YYYY-MM-DD。"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                before = self.store.get_user_search_settings("telegram:123")
                await self.service.handle_inbound(self._telegram_event(text))
                self.assertEqual(self.telegram.replies[-1][1].text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"), before
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC2_AC3_cross_channel_command_vocabulary_is_silent(self) -> None:
        await self.service.handle_inbound(self._telegram_event("/查詢"))
        await self.service.handle_inbound(self._telegram_event("/目的地 FUK"))
        await self.service.handle_inbound(self._telegram_event("/foo"))
        await self.service.handle_inbound(self._telegram_event("hello"))
        self.assertEqual(self.telegram.replies, [])

        await self.service.handle_inbound(self._line_event("/query"))
        await self.service.handle_inbound(self._line_event("/destination FUK"))
        await self.service.handle_inbound(self._line_event("/foo"))
        self.assertEqual(self.line.replies, [])

        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC2_line_chinese_commands_still_work_unchanged(self) -> None:
        await self.service.handle_inbound(self._line_event("/目的地 kix"))
        await self.service.handle_inbound(self._line_event("/目的地"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        self.assertIn("KIX", self.line.replies[-1][1].text)
        self.assertIn("目前旅遊目的地", self.line.replies[-1][1].text)

    async def test_AC1_telegram_query_command_acknowledges_and_pushes_result(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
            ),
            NOW,
        )
        await self.service.handle_inbound(self._telegram_event("/query"))
        self.assertEqual(
            self.telegram.replies[-1][1].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.telegram.pushes), 1)
        pushed = self.telegram.pushes[-1][1]
        self.assertIsInstance(pushed, CarouselMessage)
        payload = message_payloads((pushed,))[0]
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("<blockquote expandable>", payload["text"])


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

    def test_AC1_slash_command_normalizes_to_message(self) -> None:
        event = normalize_update(self._update(text="/query"), self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "message")
        self.assertEqual(event.text, "/query")

    def test_AC4_start_with_bot_suffix_normalizes_to_welcome(self) -> None:
        event = normalize_update(self._update(text="/start@mybot"), self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "welcome")

    def test_old_chinese_slash_still_normalizes_as_message_text(self) -> None:
        # Normalization is vocabulary-agnostic; service parsing decides it is unknown.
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

    async def test_AC1_delete_my_commands_clears_default_scope_without_parameters(
        self,
    ) -> None:
        requests: list[tuple[str, str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(
                (request.method, request.url.path, json.loads(request.content))
            )
            return httpx.Response(200, json={"ok": True, "result": True})

        client = HttpTelegramClient("test-token", transport=httpx.MockTransport(handler))
        try:
            await client.delete_my_commands()
        finally:
            await client.close()
        self.assertEqual(
            requests, [("POST", "/bottest-token/deleteMyCommands", {})]
        )

    async def test_AC1_delete_my_commands_error_raises_transport_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False})

        client = HttpTelegramClient("test-token", transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(TelegramApiError):
                await client.delete_my_commands()
        finally:
            await client.close()

    async def test_telegram_errors_redact_bot_token(self) -> None:
        secret = "123456:SECRET-TOKEN"
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"ok": False})

        client = HttpTelegramClient(secret, transport=httpx.MockTransport(handler))
        try:
            for call in (client.delete_my_commands, lambda: client.get_updates(0)):
                with self.subTest(call=call):
                    try:
                        await call()
                    except TelegramApiError as error:
                        self.assertNotIn(secret, str(error))
                        self.assertIn("***", str(error))
                    else:
                        self.fail("expected TelegramApiError")
        finally:
            await client.close()

    async def test_whitespace_token_is_unconfigured(self) -> None:
        client = HttpTelegramClient("   ")
        try:
            self.assertFalse(client.configured)
        finally:
            await client.close()

    async def test_AC4_blank_token_delete_my_commands_sends_no_http_request(
        self,
    ) -> None:
        for token in ("", "   "):
            with self.subTest(token=token):
                requests: list[str] = []

                def handler(request: httpx.Request) -> httpx.Response:
                    requests.append(request.url.path)
                    return httpx.Response(200, json={"ok": True})

                client = HttpTelegramClient(
                    token, transport=httpx.MockTransport(handler)
                )
                try:
                    self.assertFalse(client.configured)
                    with self.assertRaises(TelegramApiError):
                        await client.delete_my_commands()
                finally:
                    await client.close()
                self.assertEqual(requests, [])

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
    def __init__(
        self,
        batches: list[list[dict]],
        *,
        fail_delete_my_commands: Exception | None = None,
        commands_gate: asyncio.Event | None = None,
    ) -> None:
        self.batches = list(batches)
        self.calls: list[int] = []
        self.delete_my_commands_calls = 0
        self.set_my_commands_calls = 0
        self.fail_delete_my_commands = fail_delete_my_commands
        self.commands_gate = commands_gate
        self.commands_started = asyncio.Event()
        self.commands_done = asyncio.Event()

    async def delete_my_commands(self) -> None:
        self.delete_my_commands_calls += 1
        self.commands_started.set()
        try:
            if self.commands_gate is not None:
                await self.commands_gate.wait()
            if self.fail_delete_my_commands is not None:
                raise self.fail_delete_my_commands
        finally:
            self.commands_done.set()

    async def set_my_commands(self) -> None:
        self.set_my_commands_calls += 1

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
                        "message": {"chat": {"id": 123}, "text": "/query"},
                    }
                ]
            ]
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            await poller.start()
            await asyncio.wait_for(service.dispatched.wait(), timeout=1)
            await asyncio.wait_for(client.commands_done.wait(), timeout=1)
            self.assertEqual(store.get_telegram_offset(), 11)
            self.assertEqual([event.text for event in service.events], ["/query"])
            self.assertEqual(client.calls[0], 0)
            self.assertEqual(client.delete_my_commands_calls, 1)
            self.assertEqual(client.set_my_commands_calls, 0)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_AC2_restores_offset_on_start(self) -> None:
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
            await asyncio.wait_for(client.commands_done.wait(), timeout=1)
            self.assertEqual(client.calls[0], 10)
            self.assertEqual(client.delete_my_commands_calls, 1)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_AC2_start_does_not_block_while_clearing_commands(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name), telegram_allowed_chat_ids=("123",)
        )
        store = NotificationStore(":memory:")
        service = FakeService()
        gate = asyncio.Event()
        client = FakeUpdatesClient(
            [
                [
                    {
                        "update_id": 30,
                        "message": {"chat": {"id": 123}, "text": "hello"},
                    }
                ]
            ],
            commands_gate=gate,
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            await asyncio.wait_for(poller.start(), timeout=0.5)
            await asyncio.wait_for(client.commands_started.wait(), timeout=1)
            # Polling must already run and dispatch updates while the command
            # clearing request is still blocked on the gate.
            await asyncio.wait_for(service.dispatched.wait(), timeout=1)
            self.assertEqual(client.delete_my_commands_calls, 1)
            self.assertEqual(client.set_my_commands_calls, 0)
            self.assertFalse(client.commands_done.is_set())
            self.assertTrue(client.calls)
            self.assertEqual([event.text for event in service.events], ["hello"])
        finally:
            gate.set()
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_AC3_clear_commands_failure_logs_warning_and_keeps_polling(self) -> None:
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
                        "update_id": 20,
                        "message": {"chat": {"id": 123}, "text": "hello"},
                    }
                ]
            ],
            fail_delete_my_commands=RuntimeError("telegram down"),
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            with self.assertLogs("travelbot.bot.telegram", level="WARNING") as logs:
                await poller.start()
                await asyncio.wait_for(client.commands_done.wait(), timeout=1)
                await asyncio.wait_for(service.dispatched.wait(), timeout=1)
            self.assertTrue(
                any("Could not clear Telegram commands." in line for line in logs.output)
            )
            self.assertEqual(client.delete_my_commands_calls, 1)
            self.assertEqual(client.set_my_commands_calls, 0)
            self.assertEqual([event.text for event in service.events], ["hello"])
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

    async def test_AC11_daily_push_renders_channel_specific_payloads(self) -> None:
        service, provider, line, telegram, store, temp_dir = await self._make_service(
            line_ids=("U-a",), chat_ids=("123",)
        )
        try:
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, "notified")
            telegram_payload = message_payloads(telegram.push_requests[0][1])[0]
            self.assertEqual(telegram_payload["parse_mode"], "HTML")
            self.assertIn("<blockquote expandable>", telegram_payload["text"])
            self.assertNotIn("https://www.google.com", telegram_payload["text"])
            self.assertEqual(
                len(telegram_payload["reply_markup"]["inline_keyboard"]), 1
            )

            line_payload = _message_objects(line.push_requests[0][1])[0]
            self.assertEqual(line_payload["type"], "flex")
            self.assertEqual(line_payload["contents"]["type"], "carousel")
            self.assertEqual(
                line_payload["quickReply"]["items"][0]["action"],
                {"type": "message", "label": "立即查詢", "text": "/查詢"},
            )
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
            [[{"update_id": 5, "message": {"chat": {"id": 123}, "text": "/query"}}]]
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
