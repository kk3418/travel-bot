from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import httpx

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    FakeTelegramClient,
    make_date_result,
    make_offer,
    make_settings,
    register_recipients,
)
from travelbot.api import _line_event_to_inbound, create_app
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

    def test_status_message_reply_markup_is_telegram_only(self) -> None:
        markup = {
            "force_reply": True,
            "input_field_placeholder": "3碼IATA",
        }
        message = StatusMessage("請回覆", reply_markup=markup)
        self.assertEqual(
            message_payloads((message,)),
            [{"text": "請回覆", "reply_markup": markup}],
        )
        line_object = _message_objects((message,))[0]
        self.assertEqual(line_object["type"], "text")
        self.assertEqual(line_object["text"], "請回覆")
        self.assertNotIn("reply_markup", line_object)
        self.assertNotIn("keyboard", line_object)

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
            telegram_bot_token="test-token",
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

    async def test_AC2_AC3_private_start_and_message_register_recipient(
        self,
    ) -> None:
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        self.assertIn("歡迎", self.telegram.replies[-1][1].text)
        self.assertEqual(
            self.store.list_recipients(), (("telegram", "123"),)
        )
        await self.service.handle_inbound(self._telegram_event("hello"))
        self.assertEqual(
            self.store.list_recipients(), (("telegram", "123"),)
        )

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


class TelegramInteractiveSettingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name),
            telegram_bot_token="test-token",
        )
        self.clock = datetime(2027, 1, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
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
            self.settings,
            self.provider,
            router,
            self.store,
            clock=lambda: self.clock,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def _tg_event(
        self, text: str = "", *, kind: str = "message", chat_id: str = "123"
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, chat_id),
            target=ReplyTarget(chat_id, channel=TELEGRAM_CHANNEL),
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

    def _last_telegram_message(self):
        return self.telegram.replies[-1][1]

    def _keyboard_dates(self, message) -> list[str]:
        payload = message_payloads((message,))[0]
        markup = payload["reply_markup"]
        self.assertNotIn("inline_keyboard", markup)
        return [
            button["text"]
            for row in markup["keyboard"]  # type: ignore[index]
            for button in row
        ]

    async def test_AC5_bare_destination_prompts_force_reply_then_applies_next_message(
        self,
    ) -> None:
        before = self.store.get_user_search_settings("telegram:123")
        await self.service.handle_inbound(self._tg_event("/destination"))
        message = self._last_telegram_message()
        payload = message_payloads((message,))[0]
        self.assertIsInstance(message, StatusMessage)
        self.assertIn("FUK", message.text)
        self.assertIn("TPE", message.text)
        self.assertIn("3 碼 IATA", message.text)
        self.assertTrue(payload["reply_markup"]["force_reply"])
        self.assertIn(
            "3碼IATA", payload["reply_markup"]["input_field_placeholder"]
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), before
        )

        await self.service.handle_inbound(self._tg_event("kix"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination,
            "KIX",
        )
        self.assertEqual(
            self._last_telegram_message().text,
            "已將旅遊目的地設為 KIX（TPE ⇄ KIX）。",
        )
        self.assertNotIn(
            "reply_markup",
            message_payloads((self._last_telegram_message(),))[0],
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("nrt"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination,
            "KIX",
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC5_AC11_invalid_destination_clears_pending_without_changes(
        self,
    ) -> None:
        for raw, expected in (
            ("XX", "目的地需為 3 碼 IATA 機場代碼。"),
            ("TPE", "目的地不得與出發地相同（TPE）。"),
        ):
            with self.subTest(raw=raw):
                await self.service.handle_inbound(self._tg_event("/destination"))
                await self.service.handle_inbound(self._tg_event(raw))
                self.assertEqual(self._last_telegram_message().text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event("KIX"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC6_bare_days_prompts_force_reply_then_applies_next_message(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/days"))
        message = self._last_telegram_message()
        payload = message_payloads((message,))[0]
        self.assertIn("6 天", message.text)
        self.assertIn("2～14", message.text)
        self.assertTrue(payload["reply_markup"]["force_reply"])
        self.assertIn(
            "2～14", payload["reply_markup"]["input_field_placeholder"]
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").trip_days, 8
        )
        self.assertEqual(
            self._last_telegram_message().text,
            "已將旅遊天數設為 8 天（8 天 7 夜）。",
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("9"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").trip_days, 8
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC6_AC11_invalid_days_clears_pending_with_validation_copy(
        self,
    ) -> None:
        for raw in ("abc", "1", "15"):
            with self.subTest(raw=raw):
                await self.service.handle_inbound(self._tg_event("/days"))
                await self.service.handle_inbound(self._tg_event(raw))
                self.assertEqual(
                    self._last_telegram_message().text,
                    "旅遊天數需為 2～14 的整數。",
                )
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event("8"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )

    async def test_AC6_ADD2_days_above_current_search_days_is_rejected(
        self,
    ) -> None:
        saved = UserSearchSettings(
            date_start=date(2027, 2, 8), date_end=date(2027, 2, 14)
        )
        self.store.save_user_search_settings(
            "telegram:123", saved, self.clock
        )
        await self.service.handle_inbound(self._tg_event("/days"))
        message = self._last_telegram_message()
        self.assertIn("2～7", message.text)
        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(
            self._last_telegram_message().text,
            "旅遊天數（8 天）不得大於搜索天數（7 天）。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), saved
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(self.provider.plans, [])

    async def test_AC7_bare_dates_uses_date_keyboards_and_two_step_input(self) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        first = self._last_telegram_message()
        self.assertIsInstance(first, StatusMessage)
        self.assertIn("2027-02-01", first.text)
        self.assertIn("2027-02-14", first.text)
        self.assertIn("YYYY-MM-DD", first.text)
        payload = message_payloads((first,))[0]
        self.assertTrue(payload["reply_markup"]["one_time_keyboard"])
        expected_start_buttons = [
            (date(2027, 2, 1) + timedelta(days=offset)).isoformat()
            for offset in range(14)
        ]
        self.assertEqual(
            self._keyboard_dates(first), expected_start_buttons
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        second = self._last_telegram_message()
        self.assertIn("2027-02-08", second.text)
        self.assertIn("YYYY-MM-DD", second.text)
        self.assertEqual(
            self._keyboard_dates(second),
            [
                (date(2027, 2, 8) + timedelta(days=offset)).isoformat()
                for offset in range(14)
            ],
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("2027-02-21"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 21)
            ),
        )
        self.assertEqual(
            self._last_telegram_message().text,
            "已將搜索日期設為 2027-02-08～2027-02-21（共 14 天）。",
        )
        self.assertEqual(
            message_payloads((self._last_telegram_message(),))[0][
                "reply_markup"
            ],
            {"remove_keyboard": True},
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-03-01"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").date_start,
            date(2027, 2, 8),
        )

    async def test_AC7_dates_keyboard_supports_latest_representable_start(self) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("9999-12-18"))
        self.assertEqual(
            self._keyboard_dates(self._last_telegram_message()),
            [
                (date(9999, 12, 18) + timedelta(days=offset)).isoformat()
                for offset in range(14)
            ],
        )
        await self.service.handle_inbound(self._tg_event("9999-12-31"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(9999, 12, 18), date_end=date(9999, 12, 31)
            ),
        )
        self.assertEqual(
            self._last_telegram_message().text,
            "已將搜索日期設為 9999-12-18～9999-12-31（共 14 天）。",
        )

    async def test_AC8_invalid_date_format_clears_pending_and_removes_keyboard(
        self,
    ) -> None:
        cases = (
            (("/dates", "2027/02/08"), "日期格式需為 YYYY-MM-DD。"),
            (
                ("/dates", "2027-02-08", "2027/02/21"),
                "日期格式需為 YYYY-MM-DD。",
            ),
        )
        for steps, expected in cases:
            with self.subTest(steps=steps):
                self.store.clear_user_search_settings("telegram:123")
                for step in steps:
                    await self.service.handle_inbound(self._tg_event(step))
                self.assertEqual(self._last_telegram_message().text, expected)
                self.assertEqual(
                    message_payloads((self._last_telegram_message(),))[0][
                        "reply_markup"
                    ],
                    {"remove_keyboard": True},
                )
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event("2027-02-08"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )

    async def test_AC8_invalid_date_rules_clear_pending_and_remove_keyboard(
        self,
    ) -> None:
        cases = (
            (
                UserSearchSettings(),
                ("/dates", "2027-02-21", "2027-02-08"),
                "搜索日期開始日不得晚於結束日。",
            ),
            (
                UserSearchSettings(),
                ("/dates", "2027-02-01", "2027-02-15"),
                "搜索日期範圍（含頭尾）不得超過 14 天。",
            ),
            (
                UserSearchSettings(trip_days=8),
                ("/dates", "2027-02-08", "2027-02-14"),
                "旅遊天數（8 天）不得大於搜索天數（7 天）。",
            ),
            (
                UserSearchSettings(),
                ("/dates", "9999-12-19"),
                "日期超出可選範圍。",
            ),
            (
                UserSearchSettings(),
                ("/dates", "9999-12-31"),
                "日期超出可選範圍。",
            ),
        )
        for saved, steps, expected in cases:
            with self.subTest(steps=steps):
                self.store.clear_user_search_settings("telegram:123")
                if saved != UserSearchSettings():
                    self.store.save_user_search_settings(
                        "telegram:123", saved, self.clock
                    )
                for step in steps:
                    await self.service.handle_inbound(self._tg_event(step))
                self.assertEqual(self._last_telegram_message().text, expected)
                self.assertEqual(
                    message_payloads((self._last_telegram_message(),))[0][
                        "reply_markup"
                    ],
                    {"remove_keyboard": True},
                )
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"), saved
                )
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event("2027-02-08"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"), saved
                )

    async def test_AC9_inline_arguments_still_apply_directly_without_pending(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/destination kix"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination,
            "KIX",
        )
        self.assertIn("已將旅遊目的地設為 KIX", self._last_telegram_message().text)
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("nrt"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination,
            "KIX",
        )

        await self.service.handle_inbound(self._tg_event("/days 8"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").trip_days, 8
        )
        self.assertEqual(
            self._last_telegram_message().text,
            "已將旅遊天數設為 8 天（8 天 7 夜）。",
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("9"))
        self.assertEqual(len(self.telegram.replies), reply_count)

        await self.service.handle_inbound(
            self._tg_event("/dates 2027-02-08 2027-02-21")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 21)),
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-03-01"))
        self.assertEqual(len(self.telegram.replies), reply_count)

        cases = (
            ("/days abc", TELEGRAM_INVALID_TRIP_DAYS_MESSAGE),
            ("/dates 2027-02-08", TELEGRAM_DATE_USAGE_MESSAGE),
            ("/destination A B C", TELEGRAM_DESTINATION_USAGE_MESSAGE),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                before = self.store.get_user_search_settings("telegram:123")
                await self.service.handle_inbound(self._tg_event(text))
                self.assertEqual(self._last_telegram_message().text, expected)
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event("FUK"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"), before
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC10_slash_commands_cancel_pending_before_executing(self) -> None:
        await self.service.handle_inbound(self._tg_event("/days"))
        await self.service.handle_inbound(self._tg_event("/destination kix"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination,
            "KIX",
        )
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").trip_days
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").trip_days
        )

        await self.service.handle_inbound(self._tg_event("/days"))
        await self.service.handle_inbound(self._tg_event("/query"))
        self.assertEqual(
            self._last_telegram_message().text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.telegram.pushes), 1)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").trip_days
        )

        await self.service.handle_inbound(self._tg_event("/days"))
        await self.service.handle_inbound(self._tg_event("/reset"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("/days"))
        await self.service.handle_inbound(self._tg_event(kind="welcome"))
        self.assertIn("歡迎", self._last_telegram_message().text)
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").trip_days
        )

        await self.service.handle_inbound(self._tg_event("/days"))
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("/foo"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        await self.service.handle_inbound(self._tg_event("8"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").trip_days
        )

    async def test_AC5_AC6_AC10_failed_prompt_does_not_clear_newer_same_command_pending(
        self,
    ) -> None:
        class RacingTelegramClient(FakeTelegramClient):
            def __init__(self) -> None:
                super().__init__()
                self.first_started = asyncio.Event()
                self.release_first = asyncio.Event()
                self.second_done = asyncio.Event()
                self.reply_calls = 0

            async def reply(self, target, messages) -> None:
                self.reply_calls += 1
                call_number = self.reply_calls
                if call_number == 1:
                    self.first_started.set()
                    await self.release_first.wait()
                    raise TelegramApiError("mock first prompt failure")
                await super().reply(target, messages)
                if call_number == 2:
                    self.second_done.set()

        client = RacingTelegramClient()
        service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: client}),
            self.store,
            clock=lambda: self.clock,
        )
        first_prompt = asyncio.create_task(
            service.handle_inbound(self._tg_event("/destination"))
        )
        try:
            await asyncio.wait_for(client.first_started.wait(), timeout=1)
            second_prompt = asyncio.create_task(
                service.handle_inbound(self._tg_event("/destination"))
            )
            await asyncio.wait_for(client.second_done.wait(), timeout=1)
            client.release_first.set()
            await asyncio.wait_for(
                asyncio.gather(first_prompt, second_prompt), timeout=1
            )
        finally:
            client.release_first.set()
            await asyncio.gather(first_prompt, return_exceptions=True)
        self.assertEqual(len(client.replies), 1)
        await service.handle_inbound(self._tg_event("kix"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").destination,
            "KIX",
        )
        self.assertEqual(
            client.replies[-1][1].text,
            "已將旅遊目的地設為 KIX（TPE ⇄ KIX）。",
        )

    async def test_AC10_slash_command_cancels_pending_dates_stage(self) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        await self.service.handle_inbound(self._tg_event("/destination kix"))
        self.assertEqual(
            self._last_telegram_message().text,
            "已將旅遊目的地設為 KIX（TPE ⇄ KIX）。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX"),
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-02-21"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX"),
        )

    async def test_AC10_pending_is_per_user_and_lost_on_restart(self) -> None:
        await self.service.handle_inbound(self._tg_event("/days", chat_id="123"))
        await self.service.handle_inbound(self._tg_event("8", chat_id="456"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(self._tg_event("8", chat_id="123"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").trip_days, 8
        )

        await self.service.handle_inbound(self._tg_event("/days", chat_id="123"))
        restarted_telegram = FakeTelegramClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: restarted_telegram}),
            self.store,
            clock=lambda: self.clock,
        )
        await restarted.handle_inbound(self._tg_event("9", chat_id="123"))
        self.assertEqual(restarted_telegram.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").trip_days, 8
        )

    async def test_AC2_pending_state_is_set_before_prompt_reply_awaits(self) -> None:
        class GatedTelegramClient(FakeTelegramClient):
            def __init__(self) -> None:
                super().__init__()
                self.first_reply_started = asyncio.Event()
                self.release_first_reply = asyncio.Event()
                self.second_reply_done = asyncio.Event()
                self.reply_calls = 0

            async def reply(self, target, messages) -> None:
                self.reply_calls += 1
                call_number = self.reply_calls
                if call_number == 1:
                    self.first_reply_started.set()
                    await self.release_first_reply.wait()
                await super().reply(target, messages)
                if call_number >= 2:
                    self.second_reply_done.set()

        gated = GatedTelegramClient()
        service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: gated}),
            self.store,
            clock=lambda: self.clock,
        )
        prompt_task = asyncio.create_task(
            service.handle_inbound(self._tg_event("/days"))
        )
        try:
            await asyncio.wait_for(gated.first_reply_started.wait(), timeout=1)
            input_task = asyncio.create_task(
                service.handle_inbound(self._tg_event("8"))
            )
            await asyncio.wait_for(gated.second_reply_done.wait(), timeout=1)
            self.assertEqual(
                self.store.get_user_search_settings("telegram:123").trip_days, 8
            )
            self.assertFalse(prompt_task.done())
            gated.release_first_reply.set()
            await asyncio.wait_for(
                asyncio.gather(prompt_task, input_task), timeout=1
            )
        finally:
            gated.release_first_reply.set()
            await asyncio.gather(prompt_task, return_exceptions=True)

    async def test_AC5_AC6_AC7_prompt_send_failure_clears_pending(self) -> None:
        class FailingTelegramClient(FakeTelegramClient):
            def __init__(self) -> None:
                super().__init__()
                self.fail_next_reply = False

            async def reply(self, target, messages) -> None:
                if self.fail_next_reply:
                    self.fail_next_reply = False
                    raise TelegramApiError("mock prompt failure")
                await super().reply(target, messages)

        for action in ("/destination", "/days", "/dates"):
            with self.subTest(action=action):
                client = FailingTelegramClient()
                service = TravelBotService(
                    self.settings,
                    self.provider,
                    TransportRouter({TELEGRAM_CHANNEL: client}),
                    self.store,
                    clock=lambda: self.clock,
                )
                client.fail_next_reply = True
                await service.handle_inbound(self._tg_event(action))
                self.assertEqual(client.replies, [])
                await service.handle_inbound(self._tg_event("hello"))
                self.assertEqual(client.replies, [])
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )

        client = FailingTelegramClient()
        service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: client}),
            self.store,
            clock=lambda: self.clock,
        )
        await service.handle_inbound(self._tg_event("/dates"))
        self.assertEqual(len(client.replies), 1)
        client.fail_next_reply = True
        await service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(client.replies), 1)
        await service.handle_inbound(self._tg_event("2027-02-21"))
        self.assertEqual(len(client.replies), 1)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(self.provider.plans, [])

    async def test_ADD2_line_bare_commands_are_interactive_without_telegram_markup(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/目的地"))
        reply = self.line.replies[-1][1]
        self.assertIn("目前旅遊目的地", reply.text)
        self.assertIn("3 碼 IATA", reply.text)
        self.assertIsNone(reply.reply_markup)
        self.assertIsNone(reply.line_date_picker)
        await self.service.handle_inbound(self._line_event("KIX"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        self.assertEqual(
            self.line.replies[-1][1].text,
            "已將旅遊目的地設為 KIX（TPE ⇄ KIX）。",
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)

        await self.service.handle_inbound(self._line_event("/天數"))
        reply = self.line.replies[-1][1]
        self.assertIn("目前旅遊天數", reply.text)
        self.assertIn("2～14", reply.text)
        self.assertIsNone(reply.reply_markup)
        await self.service.handle_inbound(self._line_event("8"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").trip_days, 8
        )

        await self.service.handle_inbound(self._line_event("/日期"))
        reply = self.line.replies[-1][1]
        self.assertIn("目前搜索日期", reply.text)
        self.assertIn("YYYY-MM-DD", reply.text)
        self.assertIsNone(reply.reply_markup)
        self.assertIsNotNone(reply.line_date_picker)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-1").date_start
        )
        end_picker = self.line.replies[-1][1].line_date_picker
        self.assertIsNotNone(end_picker)
        await self.service.handle_inbound(self._line_event("2027-02-21"))
        settings = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 21)),
        )

        await self.service.handle_inbound(self._line_event("/目的地 kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)


class InboundNormalizationParityTests(unittest.TestCase):
    def test_line_and_telegram_produce_same_inbound_shape(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(Path(temp_dir.name))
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
                    "message": {"chat": {"id": 123, "type": "private"}, "text": "/目的地 kix"},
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
        self.settings = make_settings(Path(self.temp_dir.name))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _update(self, *, text: str, chat_id=123) -> dict:
        return {"update_id": 1, "message": {"chat": {"id": chat_id, "type": "private"}, "text": text}}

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
        update = {
            "update_id": 1,
            "message": {"chat": {"id": 123, "type": "private"}, "photo": []},
        }
        self.assertIsNone(normalize_update(update, self.settings))

    def test_AC1_any_private_chat_is_accepted(self) -> None:
        event = normalize_update(
            self._update(text="/query", chat_id=999), self.settings
        )
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.recipient, Recipient(TELEGRAM_CHANNEL, "999"))

    def test_AC2_non_private_or_missing_chat_type_is_ignored(self) -> None:
        for chat_type in ("group", "supergroup", "channel", None):
            with self.subTest(chat_type=chat_type):
                chat: dict[str, object] = {"id": 123}
                if chat_type is not None:
                    chat["type"] = chat_type
                update = {
                    "update_id": 1,
                    "message": {"chat": chat, "text": "/query"},
                }
                self.assertIsNone(normalize_update(update, self.settings))

    def test_AC2_missing_or_blank_chat_id_is_ignored(self) -> None:
        for chat in ({"type": "private"}, {"id": "", "type": "private"}):
            with self.subTest(chat=chat):
                update = {
                    "update_id": 1,
                    "message": {"chat": chat, "text": "/query"},
                }
                self.assertIsNone(normalize_update(update, self.settings))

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

    async def test_AC1_set_my_commands_registers_all_english_commands(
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
            await client.set_my_commands()
            self.assertFalse(hasattr(client, "delete_my_commands"))
        finally:
            await client.close()
        expected_commands = [
            {"command": "start", "description": "開始使用與查看指令說明"},
            {"command": "query", "description": "立即查詢目前設定"},
            {"command": "destination", "description": "查看或設定目的地（3碼IATA）"},
            {"command": "days", "description": "查看或設定旅遊天數"},
            {"command": "dates", "description": "查看或設定搜索日期區間"},
            {"command": "reset", "description": "清除個人設定，回復預設"},
        ]
        self.assertEqual(
            requests,
            [
                (
                    "POST",
                    "/bottest-token/setMyCommands",
                    {"commands": expected_commands},
                )
            ],
        )

    async def test_AC1_set_my_commands_error_raises_transport_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False})

        client = HttpTelegramClient("test-token", transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(TelegramApiError):
                await client.set_my_commands()
        finally:
            await client.close()

    async def test_telegram_errors_redact_bot_token(self) -> None:
        secret = "123456:SECRET-TOKEN"
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"ok": False})

        client = HttpTelegramClient(secret, transport=httpx.MockTransport(handler))
        try:
            for call in (client.set_my_commands, lambda: client.get_updates(0)):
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

    async def test_AC4_blank_token_set_my_commands_sends_no_http_request(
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
                        await client.set_my_commands()
                finally:
                    await client.close()
                self.assertEqual(requests, [])

    async def test_push_sends_send_message_payload(self) -> None:
        sent: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"ok": True})

        client = HttpTelegramClient("test-token", transport=httpx.MockTransport(handler))
        try:
            await client.push(
                "123",
                (
                    StatusMessage(
                        "請回覆新的目的地",
                        reply_markup={"force_reply": True},
                    ),
                ),
            )
        finally:
            await client.close()
        self.assertEqual(
            sent,
            [
                (
                    "/bottest-token/sendMessage",
                    {
                        "chat_id": "123",
                        "text": "請回覆新的目的地",
                        "reply_markup": {"force_reply": True},
                    },
                )
            ],
        )


class FakeUpdatesClient:
    def __init__(
        self,
        batches: list[list[dict]],
        *,
        fail_set_my_commands: Exception | None = None,
        commands_gate: asyncio.Event | None = None,
    ) -> None:
        self.batches = list(batches)
        self.calls: list[int] = []
        self.delete_my_commands_calls = 0
        self.set_my_commands_calls = 0
        self.fail_set_my_commands = fail_set_my_commands
        self.commands_gate = commands_gate
        self.commands_started = asyncio.Event()
        self.commands_done = asyncio.Event()

    async def delete_my_commands(self) -> None:
        # Spy: the poller must not clear the restored command menu.
        self.delete_my_commands_calls += 1

    async def set_my_commands(self) -> None:
        self.set_my_commands_calls += 1
        self.commands_started.set()
        try:
            if self.commands_gate is not None:
                await self.commands_gate.wait()
            if self.fail_set_my_commands is not None:
                raise self.fail_set_my_commands
        finally:
            self.commands_done.set()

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
        settings = make_settings(Path(temp_dir.name))
        store = NotificationStore(":memory:")
        service = FakeService()
        client = FakeUpdatesClient(
            [
                [
                    {
                        "update_id": 10,
                        "message": {"chat": {"id": 123, "type": "private"}, "text": "/query"},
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
            self.assertEqual(client.set_my_commands_calls, 1)
            self.assertEqual(client.delete_my_commands_calls, 0)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_AC2_restores_offset_on_start(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(Path(temp_dir.name))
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
            self.assertEqual(client.set_my_commands_calls, 1)
            self.assertEqual(client.delete_my_commands_calls, 0)
        finally:
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_AC2_start_does_not_block_while_registering_commands(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(Path(temp_dir.name))
        store = NotificationStore(":memory:")
        service = FakeService()
        gate = asyncio.Event()
        client = FakeUpdatesClient(
            [
                [
                    {
                        "update_id": 30,
                        "message": {"chat": {"id": 123, "type": "private"}, "text": "hello"},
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
            # registration request is still blocked on the gate.
            await asyncio.wait_for(service.dispatched.wait(), timeout=1)
            self.assertEqual(client.set_my_commands_calls, 1)
            self.assertEqual(client.delete_my_commands_calls, 0)
            self.assertFalse(client.commands_done.is_set())
            self.assertTrue(client.calls)
            self.assertEqual([event.text for event in service.events], ["hello"])
        finally:
            gate.set()
            await poller.stop()
            store.close()
            temp_dir.cleanup()

    async def test_AC3_register_commands_failure_logs_warning_and_keeps_polling(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(Path(temp_dir.name))
        store = NotificationStore(":memory:")
        service = FakeService()
        client = FakeUpdatesClient(
            [
                [
                    {
                        "update_id": 20,
                        "message": {"chat": {"id": 123, "type": "private"}, "text": "hello"},
                    }
                ]
            ],
            fail_set_my_commands=RuntimeError("telegram down"),
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            with self.assertLogs("travelbot.bot.telegram", level="WARNING") as logs:
                await poller.start()
                await asyncio.wait_for(client.commands_done.wait(), timeout=1)
                await asyncio.wait_for(service.dispatched.wait(), timeout=1)
            self.assertTrue(
                any("Could not register Telegram commands." in line for line in logs.output)
            )
            self.assertEqual(client.set_my_commands_calls, 1)
            self.assertEqual(client.delete_my_commands_calls, 0)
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
            telegram_bot_token="test-token",
            daily_search_limit=daily_search_limit,
        )
        store = NotificationStore(":memory:")
        register_recipients(
            store, line=tuple(line_ids), telegram=tuple(chat_ids), now=NOW
        )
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

    async def test_ADD2_group_and_channel_order_follows_registration(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        try:
            settings = make_settings(
                Path(temp_dir.name), telegram_bot_token="test-token"
            )
            store = NotificationStore(":memory:")
            for channel, user_id in (
                ("line", "U-a"),
                ("telegram", "123"),
                ("line", "U-b"),
            ):
                store.register_recipient(channel, user_id, NOW)
            for key in ("line:U-a", "telegram:123", "line:U-b"):
                store.save_user_search_settings(
                    key,
                    UserSearchSettings(
                        date_start=date(2027, 2, 8),
                        date_end=date(2027, 2, 13),
                    ),
                    NOW,
                )
            provider = FakeFlightProvider(
                (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
            )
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
                result = await service.run_daily_search(NOW)
                self.assertEqual(result.status, "notified")
                self.assertEqual(len(provider.plans), 1)
                self.assertEqual(
                    [recipient for recipient, _ in line.push_requests],
                    ["U-a", "U-b"],
                )
                self.assertEqual(
                    [recipient for recipient, _ in telegram.push_requests],
                    ["123"],
                )
            finally:
                store.close()
        finally:
            temp_dir.cleanup()

    async def test_channel_unconfigured_skips_telegram_recipients(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name),
            telegram_bot_token="",  # Telegram not configured
        )
        store = NotificationStore(":memory:")
        register_recipients(store, line=("U-a",), telegram=("123",), now=NOW)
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
            [[{"update_id": 5, "message": {"chat": {"id": 123, "type": "private"}, "text": "/query"}}]]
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


class TelegramStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_AC4_blank_token_does_not_create_poller_or_register_commands(
        self,
    ) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name),
            telegram_bot_token="",
        )
        store = NotificationStore(":memory:")
        try:
            with mock.patch("travelbot.api.TelegramPoller") as poller_cls:
                app = create_app(
                    settings,
                    provider=FakeFlightProvider(),
                    transport=None,
                    store=store,
                    start_scheduler=False,
                )
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://test",
                    ) as client:
                        response = await client.get("/health")
                poller_cls.assert_not_called()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["telegram_bot"], "unconfigured")
        finally:
            store.close()
            temp_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
