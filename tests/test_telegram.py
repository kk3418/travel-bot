from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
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
    TELEGRAM_AIRLINES_USAGE_MESSAGE,
    TELEGRAM_DATE_USAGE_MESSAGE,
    TELEGRAM_DESTINATION_USAGE_MESSAGE,
    TELEGRAM_INVALID_AIRLINE_MESSAGE,
    TELEGRAM_NOTIFY_USAGE_MESSAGE,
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
    offer_text,
)
from travelbot.models import (
    SearchOutcome,
    UserNotifySettings,
    UserSearchSettings,
)
from travelbot.service import (
    AIRLINES_ADD_PROMPT,
    AIRLINES_AT_LEAST_ONE_MESSAGE,
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    TravelBotService,
    _add_calendar_months,
    _telegram_calendar_keyboard,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def make_outcome(offers, *, failed_dates=()) -> SearchOutcome:
    return SearchOutcome(
        status="results", offers=tuple(offers), failed_dates=tuple(failed_dates)
    )


def make_offers(
    count: int,
    *,
    start_price: int = 10000,
    departure_date: date = date(2027, 2, 8),
    return_date: date = date(2027, 2, 13),
):
    """Build ``count`` offers on one date pair with ascending prices/URLs."""
    return tuple(
        make_offer(
            departure_date=departure_date,
            return_date=return_date,
            total_price_twd=start_price + index,
            booking_url=(
                "https://www.google.com/travel/flights/search"
                f"?tfs=offer{index}"
            ),
        )
        for index in range(count)
    )


class _HtmlStructureParser(HTMLParser):
    """Collect tags and decoded anchor (href, text) pairs from Telegram HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.anchors: list[tuple[str | None, str]] = []
        self._href: str | None = None
        self._anchor_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.anchors.append((self._href, "".join(self._anchor_text)))
            self._href = None
            self._anchor_text = []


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
    def test_AC_A13_compose_splits_offers_into_pages_of_five_up_to_four_messages(
        self,
    ) -> None:
        cases = (
            (20, [5, 5, 5, 5]),
            (12, [5, 5, 2]),
            (7, [5, 2]),
            (5, [5]),
            (1, [1]),
        )
        for count, expected_sizes in cases:
            with self.subTest(count=count):
                offers = make_offers(count)
                messages = compose_telegram(make_outcome(offers))
                self.assertEqual(len(messages), len(expected_sizes))
                self.assertTrue(
                    all(isinstance(msg, CarouselMessage) for msg in messages)
                )
                self.assertEqual(
                    [len(msg.offers) for msg in messages],  # type: ignore[union-attr]
                    expected_sizes,
                )
                self.assertEqual(
                    [offer for msg in messages for offer in msg.offers],  # type: ignore[union-attr]
                    list(offers),
                )
                payloads = message_payloads(messages)
                anchors: list[str | None] = []
                for message, payload in zip(messages, payloads):
                    self.assertEqual(payload["parse_mode"], "HTML")
                    self.assertNotIn("reply_markup", payload)
                    self.assertNotIn("flex", payload)
                    self.assertLessEqual(
                        len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS  # type: ignore[arg-type]
                    )
                    parser = _HtmlStructureParser()
                    parser.feed(payload["text"])  # type: ignore[arg-type]
                    self.assertEqual(
                        parser.tags.count("a"), len(message.offers)  # type: ignore[union-attr]
                    )
                    self.assertEqual(
                        payload["text"].count("<blockquote expandable>"),  # type: ignore[union-attr]
                        len(message.offers),  # type: ignore[union-attr]
                    )
                    self.assertEqual(
                        payload["text"].count("✈️ 低價機票提醒"),  # type: ignore[union-attr]
                        len(message.offers),  # type: ignore[union-attr]
                    )
                    anchors.extend(href for href, _ in parser.anchors)
                self.assertEqual(
                    anchors, [offer.booking_url for offer in offers]
                )

    def test_AC_A13_compose_caps_at_twenty_offers_and_four_messages(self) -> None:
        offers = make_offers(23)
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 4)
        self.assertEqual(
            [len(msg.offers) for msg in messages],  # type: ignore[union-attr]
            [5, 5, 5, 5],
        )
        delivered = [
            offer for msg in messages for offer in msg.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(delivered, list(offers[:20]))
        payloads = message_payloads(messages)
        rendered = "\n".join(str(payload["text"]) for payload in payloads)
        for dropped in offers[20:]:
            self.assertNotIn(dropped.booking_url, rendered)
            self.assertNotIn(f"NT${dropped.total_price_twd:,}", rendered)

    def test_AC_A13_oversized_offer_drop_does_not_affect_other_pages(self) -> None:
        offers = list(make_offers(7))
        oversized = make_offer(
            departure_date=date(2027, 2, 8),
            return_date=date(2027, 2, 13),
            airline="航" * 5000,
            total_price_twd=offers[1].total_price_twd,
            booking_url=offers[1].booking_url,
        )
        offers[1] = oversized
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 2)
        self.assertTrue(
            all(isinstance(msg, CarouselMessage) for msg in messages)
        )
        self.assertEqual(
            [len(msg.offers) for msg in messages],  # type: ignore[union-attr]
            [5, 1],
        )
        delivered = [
            offer for msg in messages for offer in msg.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(
            delivered,
            [offer for index, offer in enumerate(offers) if index != 1],
        )
        for payload in message_payloads(messages):
            self.assertLessEqual(
                len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS  # type: ignore[arg-type]
            )
            self.assertNotIn(oversized.booking_url, payload["text"])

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

    def test_AC1_carousel_renders_clickable_summary_links_and_collapsed_details_without_buttons(self) -> None:
        offers = (
            make_offer(),
            make_offer(
                airline="中華航空",
                airline_code="CI",
                total_price_twd=15000,
                booking_url=(
                    "https://www.google.com/travel/flights/search?tfs=second"
                ),
            ),
        )
        message = compose_telegram(make_outcome(offers))[0]
        payload = message_payloads((message,))[0]
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertNotIn("flex", payload)
        self.assertNotIn("reply_markup", payload)
        text = payload["text"]
        self.assertIn("<blockquote expandable>", text)
        self.assertEqual(text.count("<blockquote expandable>"), 2)
        for offer in offers:
            summary = (
                f"{offer.departure_date.isoformat()}｜{offer.airline}｜"
                f"來回總價 NT${offer.total_price_twd:,}"
            )
            anchor = f'<a href="{offer.booking_url}">{summary}</a>'
            # The summary line itself is the clickable link, placed directly
            # under the title and before the collapsed details.
            self.assertIn(
                f"✈️ 低價機票提醒\n{anchor}\n<blockquote expandable>",
                text,
            )
            # The raw URL is only behind the link, not a separate visible line.
            self.assertEqual(text.count(offer.booking_url), 1)
            self.assertNotIn(f"\n{offer.booking_url}\n", text)
        # Route and full details are inside the expandable blockquote.
        for detail in ("TPE ⇄ FUK", "去程 08:30–12:00（3 小時 30 分）", "回程 2027-02-13"):
            self.assertIn(detail, text)
        parser = _HtmlStructureParser()
        parser.feed(text)
        self.assertEqual(parser.tags.count("a"), 2)
        self.assertEqual(
            [href for href, _ in parser.anchors],
            [offer.booking_url for offer in offers],
        )
        self.assertEqual(
            [anchor_text for _, anchor_text in parser.anchors],
            [
                f"{offer.departure_date.isoformat()}｜{offer.airline}｜"
                f"來回總價 NT${offer.total_price_twd:,}"
                for offer in offers
            ],
        )

    def test_AC_A14_failed_dates_are_silently_omitted_from_results(self) -> None:
        offer = make_offer()
        message = CarouselMessage(
            offers=(offer,),
            failed_dates=(date(2027, 2, 10), date(2027, 2, 11)),
        )
        payload = message_payloads((message,))[0]
        text = str(payload["text"])
        self.assertNotIn("⚠️", text)
        self.assertNotIn("部分日期查價失敗", text)
        self.assertNotIn("失敗", text)
        self.assertEqual(
            text,
            str(
                message_payloads((CarouselMessage(offers=(offer,)),))[0][
                    "text"
                ]
            ),
        )

        # Synthetic mixed outcome (results + failed_dates): only successful
        # offers render, with no failure annotation anywhere.
        mixed = make_outcome(
            (offer,), failed_dates=(date(2027, 2, 10), date(2027, 2, 11))
        )
        mixed_messages = compose_telegram(mixed)
        self.assertEqual(len(mixed_messages), 1)
        self.assertIsInstance(mixed_messages[0], CarouselMessage)
        self.assertEqual(
            mixed_messages[0].failed_dates,  # type: ignore[union-attr]
            (date(2027, 2, 10), date(2027, 2, 11)),
        )
        mixed_text = str(message_payloads(mixed_messages)[0]["text"])
        self.assertNotIn("⚠️", mixed_text)
        self.assertNotIn("部分日期查價失敗", mixed_text)
        self.assertNotIn("失敗", mixed_text)
        self.assertEqual(mixed_text, text)

        # All-failed outcomes produce no result carousel at all.
        failed = SearchOutcome(
            status="error",
            failed_dates=(date(2027, 2, 10),),
            error_message="boom",
        )
        self.assertEqual(compose_telegram(failed), ())

    def test_AC2_each_offer_gets_its_own_summary_link_without_inline_buttons(self) -> None:
        for count in (1, 2, 5, 8):
            with self.subTest(count=count):
                offers = make_offers(count)
                messages = compose_telegram(make_outcome(offers))
                payloads = message_payloads(messages)
                self.assertEqual(
                    sum(
                        str(payload["text"]).count("✈️ 低價機票提醒")
                        for payload in payloads
                    ),
                    count,
                )
                anchors: list[str | None] = []
                for payload in payloads:
                    self.assertNotIn("reply_markup", payload)
                    parser = _HtmlStructureParser()
                    parser.feed(payload["text"])  # type: ignore[arg-type]
                    anchors.extend(href for href, _ in parser.anchors)
                self.assertEqual(
                    anchors, [offer.booking_url for offer in offers]
                )

    def test_AC3_dynamic_text_and_href_are_html_escaped(self) -> None:
        offer = make_offer(
            airline='Air & <Fun> "Quoted" \'single\'',
            booking_url=(
                "https://www.google.com/travel/flights"
                "?tfs=abc&hl=zh-TW&curr=TWD"
            ),
        )
        message = compose_telegram(make_outcome((offer,)))[0]
        payload = message_payloads((message,))[0]
        text = payload["text"]
        self.assertIn(
            'Air &amp; &lt;Fun&gt; &quot;Quoted&quot; &#x27;single&#x27;',
            text,
        )
        self.assertNotIn("<Fun>", text)
        self.assertIn(
            'href="https://www.google.com/travel/flights'
            '?tfs=abc&amp;hl=zh-TW&amp;curr=TWD"',
            text,
        )
        self.assertNotIn(
            'href="https://www.google.com/travel/flights?tfs=abc&hl', text
        )
        parser = _HtmlStructureParser()
        parser.feed(text)
        self.assertEqual(parser.tags, ["a", "blockquote"])
        self.assertEqual(
            parser.anchors,
            [
                (
                    "https://www.google.com/travel/flights"
                    "?tfs=abc&hl=zh-TW&curr=TWD",
                    '2027-02-08｜Air & <Fun> "Quoted" \'single\'｜'
                    "來回總價 NT$16,780",
                )
            ],
        )

    def test_AC4_rendered_html_exactly_4096_is_kept_and_4097_is_dropped(self) -> None:
        base = make_offer()
        padding = TELEGRAM_MAX_TEXT_CHARS - len(offer_text(base))
        self.assertGreater(padding, 0)
        at_limit = make_offer(airline=base.airline + "航" * padding)
        self.assertEqual(len(offer_text(at_limit)), TELEGRAM_MAX_TEXT_CHARS)
        messages = compose_telegram(make_outcome((at_limit,)))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        payload = message_payloads(messages)[0]
        self.assertEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)
        self.assertIn(at_limit.booking_url, payload["text"])

        over_limit = make_offer(airline=base.airline + "航" * (padding + 1))
        self.assertEqual(
            len(offer_text(over_limit)), TELEGRAM_MAX_TEXT_CHARS + 1
        )
        over_messages = compose_telegram(make_outcome((over_limit,)))
        self.assertEqual(len(over_messages), 1)
        self.assertIsInstance(over_messages[0], StatusMessage)
        self.assertIn("已略過", over_messages[0].text)

    def test_AC4_escaped_url_expansion_counts_toward_4096_limit(self) -> None:
        raw_url = "https://example.com/?" + "&" * 1200
        self.assertLessEqual(len(raw_url), TELEGRAM_MAX_TEXT_CHARS)
        offer = make_offer(booking_url=raw_url)
        self.assertGreater(len(offer_text(offer)), TELEGRAM_MAX_TEXT_CHARS)
        messages = compose_telegram(make_outcome((offer,)))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertIn("已略過", messages[0].text)

    def test_AC10_large_html_drops_tail_offers_to_stay_within_limit(self) -> None:
        offers = tuple(
            make_offer(
                departure_date=date(2027, 2, 8),
                return_date=date(2027, 2, 13),
                booking_url=(
                    "https://www.google.com/travel/flights/search"
                    f"?tfs=large{index}"
                ),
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
                booking_url="https://www.google.com/travel/flights/search?tfs=ok"
            ),
        )
        message = compose_telegram(make_outcome(offers))[0]
        # The oversized-URL offer cannot fit; only the short one remains.
        self.assertEqual(len(message.offers), 1)
        self.assertEqual(
            message.offers[0].booking_url,
            "https://www.google.com/travel/flights/search?tfs=ok",
        )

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

        await self.service.handle_inbound(
            self._telegram_event("/airlines toggle ci")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            settings.airlines, ("BR", "CX", "IT", "JL", "JX")
        )
        airlines_text = self.telegram.replies[-1][1].text
        self.assertIn("目前航空公司：BR、CX、IT、JL、JX", airlines_text)
        self.assertNotIn("CI", airlines_text)

        await self.service.handle_inbound(self._telegram_event("/airlines"))
        self.assertIn(
            "目前航空公司：BR、CX、IT、JL、JX",
            self.telegram.replies[-1][1].text,
        )

        await self.service.handle_inbound(
            self._telegram_event("/dates 2027-02-08 2027-03-15")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 3, 15)),
        )
        dates_text = self.telegram.replies[-1][1].text
        self.assertEqual(
            dates_text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-03-15。",
        )
        self.assertNotIn("14 天", dates_text)
        self.assertNotIn("最多", dates_text)

        await self.service.handle_inbound(self._telegram_event("/dates"))
        dates_prompt = self.telegram.replies[-1][1].text
        self.assertIn("目前出發日期：2027-02-08", dates_prompt)
        self.assertIn("回程日期：2027-03-15", dates_prompt)
        self.assertNotIn("共 ", dates_prompt)
        self.assertNotIn("14 天", dates_prompt)

        await self.service.handle_inbound(self._telegram_event("/reset"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        reset_text = self.telegram.replies[-1][1].text
        self.assertIn("FUK", reset_text)
        self.assertIn("2026-12-15", reset_text)
        self.assertIn("2026-12-22", reset_text)
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("天數", reset_text)
        self.assertNotIn("6 天", reset_text)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC1_group_command_suffix_is_accepted_for_telegram(self) -> None:
        await self.service.handle_inbound(
            self._telegram_event("/destination@mybot kix")
        )
        await self.service.handle_inbound(
            self._telegram_event("/airlines@mybot toggle ci")
        )
        await self.service.handle_inbound(
            self._telegram_event("/dates@mybot 2027-02-08 2027-03-01")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(settings.destination, "KIX")
        self.assertEqual(
            settings.airlines, ("BR", "CX", "IT", "JL", "JX")
        )
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 3, 1)),
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify@mybot 09:00")
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123").daily_time,
            "09:00",
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify@mybot")
        )
        self.assertEqual(
            self.telegram.replies[-1][1].text,
            "目前每日推播：開啟（每日 09:00）",
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify@mybot off")
        )
        self.assertEqual(
            self.telegram.replies[-1][1].text, "已關閉每日推播。"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )

    async def test_AC4_telegram_start_welcome_lists_english_commands_only(
        self,
    ) -> None:
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        text = self.telegram.replies[-1][1].text
        self.assertIn("歡迎", text)
        self.assertIn("TPE ⇄ FUK", text)
        for command in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(command, text)
        self.assertIn("/notify [HH:MM|off]", text)
        self.assertIn("24 小時制", text)
        self.assertNotIn("/days", text)
        self.assertIn("出發日", text)
        self.assertIn("回程日", text)
        self.assertNotIn("最多 14 天", text)
        for chinese in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertNotIn(chinese, text)

        await self.service.handle_inbound(self._line_event(kind="welcome"))
        line_text = self.line.replies[-1][1].text
        self.assertIn("歡迎", line_text)
        self.assertIn("TPE ⇄ FUK", line_text)
        for command in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(command, line_text)
        self.assertIn("/notify [HH:MM|off]", line_text)
        self.assertIn("24 小時制", line_text)
        self.assertNotIn("/days", line_text)
        self.assertIn("出發日", line_text)
        self.assertIn("回程日", line_text)
        self.assertNotIn("最多 14 天", line_text)
        for chinese in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertNotIn(chinese, line_text)

    async def test_AC5_telegram_malformed_commands_reply_with_english_usage_only(
        self,
    ) -> None:
        cases = (
            ("/query 8", TELEGRAM_QUERY_USAGE_MESSAGE),
            ("/reset 8", TELEGRAM_RESET_USAGE_MESSAGE),
            ("/destination FUK extra", TELEGRAM_DESTINATION_USAGE_MESSAGE),
            ("/airlines unknown", TELEGRAM_AIRLINES_USAGE_MESSAGE),
            ("/airlines add CI", TELEGRAM_AIRLINES_USAGE_MESSAGE),
            ("/airlines reset now", TELEGRAM_AIRLINES_USAGE_MESSAGE),
            ("/airlines toggle", TELEGRAM_AIRLINES_USAGE_MESSAGE),
            ("/airlines toggle C", TELEGRAM_INVALID_AIRLINE_MESSAGE),
            ("/airlines toggle C1X", TELEGRAM_INVALID_AIRLINE_MESSAGE),
            ("/dates 2027-02-08", TELEGRAM_DATE_USAGE_MESSAGE),
            (
                "/dates 2027-02-08 2027-03-01 extra",
                TELEGRAM_DATE_USAGE_MESSAGE,
            ),
            ("/dates 2027-2-8 2027-02-21", "日期格式需為 YYYY-MM-DD。"),
            ("/notify 9:00", TELEGRAM_NOTIFY_USAGE_MESSAGE),
            ("/notify 24:00", TELEGRAM_NOTIFY_USAGE_MESSAGE),
            ("/notify on", TELEGRAM_NOTIFY_USAGE_MESSAGE),
            ("/notify 09:00 extra", TELEGRAM_NOTIFY_USAGE_MESSAGE),
            ("/notify off extra", TELEGRAM_NOTIFY_USAGE_MESSAGE),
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

    async def test_AC_A6_dates_direct_command_accepts_over_14_days_and_rejects_invalid(
        self,
    ) -> None:
        invalid_cases = (
            ("/dates 2026-12-13 2026-12-20", "出發日不得早於今天。"),
            ("/dates 2027-02-21 2027-02-08", "出發日不得晚於回程日。"),
            ("/dates 2027-02-30 2027-03-01", "日期格式需為 YYYY-MM-DD。"),
        )
        for text, expected in invalid_cases:
            with self.subTest(text=text):
                before = self.store.get_user_search_settings("telegram:123")
                await self.service.handle_inbound(self._telegram_event(text))
                self.assertEqual(self.telegram.replies[-1][1].text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"), before
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

        # 2027-02-08..2027-03-15 is 36 days inclusive, well over the old 14-day cap.
        await self.service.handle_inbound(
            self._telegram_event("/dates 2027-02-08 2027-03-15")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 3, 15)),
        )
        reply_text = self.telegram.replies[-1][1].text
        self.assertEqual(
            reply_text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-03-15。",
        )
        self.assertNotIn("14 天", reply_text)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC2_AC3_cross_channel_command_vocabulary_is_silent(self) -> None:
        for text in (
            "/查詢",
            "/目的地 FUK",
            "/help",
            "/days",
            "/days 6",
            "/foo",
            "hello",
        ):
            await self.service.handle_inbound(self._telegram_event(text))
        self.assertEqual(self.telegram.replies, [])

        for text in (
            "/查詢",
            "/目的地 FUK",
            "/start",
            "/days",
            "/days 6",
            "/foo",
        ):
            await self.service.handle_inbound(self._line_event(text))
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

    async def test_AC2_line_english_commands_work_unchanged(self) -> None:
        await self.service.handle_inbound(self._line_event("/destination kix"))
        await self.service.handle_inbound(self._line_event("/destination"))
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
        self.assertIn(
            f'<a href="{pushed.offers[0].booking_url}">'
            "2027-02-08｜台灣虎航｜來回總價 NT$16,780</a>",
            payload["text"],
        )
        self.assertNotIn("reply_markup", payload)

    async def test_AC_A13_query_splits_20_offers_into_four_messages(self) -> None:
        offers = make_offers(20)
        self.provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8), offers=tuple(reversed(offers))
                ),
            )
        )
        self.service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            self.store,
            clock=lambda: NOW,
        )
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
        self.assertEqual(len(self.telegram.push_requests), 1)
        messages = self.telegram.push_requests[0][1]
        self.assertEqual(len(messages), 4)
        self.assertTrue(
            all(isinstance(message, CarouselMessage) for message in messages)
        )
        self.assertEqual(
            [len(message.offers) for message in messages],  # type: ignore[union-attr]
            [5, 5, 5, 5],
        )
        delivered = [
            offer for message in messages for offer in message.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(delivered, list(offers))
        payloads = message_payloads(messages)
        for message, payload in zip(messages, payloads):
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertNotIn("reply_markup", payload)
            text = str(payload["text"])
            self.assertLessEqual(len(text), TELEGRAM_MAX_TEXT_CHARS)
            self.assertNotIn("⚠️", text)
            self.assertNotIn("部分日期查價失敗", text)
            self.assertEqual(
                text.count("✈️ 低價機票提醒"),
                len(message.offers),  # type: ignore[union-attr]
            )
            parser = _HtmlStructureParser()
            parser.feed(text)
            self.assertEqual(
                parser.tags.count("a"),
                len(message.offers),  # type: ignore[union-attr]
            )
            self.assertEqual(
                parser.tags.count("blockquote"),
                len(message.offers),  # type: ignore[union-attr]
            )

    async def test_AC_A14_query_all_failed_returns_error_status_without_warning(
        self,
    ) -> None:
        self.provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    status="error",
                    error_message="upstream exploded",
                ),
            )
        )
        self.service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            self.store,
            clock=lambda: NOW,
        )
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
        self.assertEqual(len(self.telegram.push_requests), 1)
        messages = self.telegram.push_requests[0][1]
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertEqual(messages[0].text, GLOBAL_ERROR_MESSAGE)  # type: ignore[union-attr]
        self.assertNotIn("⚠️", messages[0].text)  # type: ignore[union-attr]
        self.assertNotIn("部分日期查價失敗", messages[0].text)  # type: ignore[union-attr]
        self.assertEqual(self.provider.plans[0].date_start, date(2027, 2, 8))
        self.assertEqual(self.provider.plans[0].date_end, date(2027, 2, 13))

    async def test_AC_A14_query_no_results_keeps_existing_status(self) -> None:
        self.provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), status="no_results"),)
        )
        self.service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            self.store,
            clock=lambda: NOW,
        )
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
        self.assertEqual(len(self.telegram.push_requests), 1)
        messages = self.telegram.push_requests[0][1]
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertEqual(messages[0].text, NO_PUSH_CONTENT_MESSAGE)  # type: ignore[union-attr]
        self.assertNotIn("⚠️", messages[0].text)  # type: ignore[union-attr]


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

    def _callback_event(
        self,
        data: str,
        *,
        callback_id: str = "cb-1",
        message_id: int = 50,
        chat_id: str = "123",
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, chat_id),
            target=ReplyTarget(chat_id, channel=TELEGRAM_CHANNEL),
            kind="callback",
            callback_query_id=callback_id,
            callback_message_id=message_id,
            callback_data=data,
        )

    def _calendar_rows(self, message) -> list[list[dict[str, str]]]:
        payload = message_payloads((message,))[0]
        markup = payload["reply_markup"]
        self.assertEqual(set(markup), {"inline_keyboard"})
        self.assertNotIn("keyboard", markup)
        return markup["inline_keyboard"]

    def _calendar_day_buttons(
        self, rows: list[list[dict[str, str]]]
    ) -> dict[str, dict[str, str]]:
        return {
            button["text"]: button
            for row in rows[2:]
            for button in row
            if button["text"].isdigit()
        }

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

    async def test_AC_A4_days_command_is_silently_ignored(self) -> None:
        for text in ("/days", "/days 6", "/days abc"):
            with self.subTest(text=text):
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event(text))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
                # No pending input was started.
                await self.service.handle_inbound(self._tg_event("8"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC1_AC2_bare_dates_calendar_layout_and_navigation(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        message = self._last_telegram_message()
        self.assertIsInstance(message, StatusMessage)
        self.assertIn("請選擇或回覆出發日期（YYYY-MM-DD）。", message.text)
        rows = self._calendar_rows(message)
        self.assertEqual(
            [button["text"] for button in rows[0]],
            ["◀", "2027年1月", "▶"],
        )
        self.assertEqual(
            [button["text"] for button in rows[1]],
            ["日", "一", "二", "三", "四", "五", "六"],
        )
        self.assertEqual(
            [button["text"] for button in rows[2]],
            ["·", "·", "·", "·", "·", "1", "2"],
        )
        self.assertEqual(len(rows), 8)
        self.assertLessEqual(len(rows), 8)
        self.assertEqual(len(rows[0]), 3)
        for row in rows[1:]:
            self.assertEqual(len(row), 7)
        days = self._calendar_day_buttons(rows)
        self.assertEqual(sorted(int(day) for day in days), list(range(1, 32)))
        for day in range(1, 32):
            self.assertEqual(
                days[str(day)]["callback_data"],
                f"tgd:d:2027-01-{day:02d}",
            )
        for row in rows:
            for button in row:
                self.assertLessEqual(
                    len(button["callback_data"].encode("utf-8")), 64
                )
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_start",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        replies_before = len(self.telegram.replies)
        await self.service.handle_inbound(
            self._callback_event("tgd:n:2027-02", callback_id="cb-nav")
        )
        self.assertEqual(self.telegram.callback_answers, ["cb-nav"])
        self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(len(self.telegram.markup_edits), 1)
        chat_id, message_id, markup = self.telegram.markup_edits[-1]
        self.assertEqual((chat_id, message_id), ("123", 50))
        edited_rows = markup["inline_keyboard"]
        self.assertEqual(
            [button["text"] for button in edited_rows[0]],
            ["◀", "2027年2月", "▶"],
        )
        self.assertEqual(
            sorted(
                int(day)
                for day in self._calendar_day_buttons(edited_rows)
            ),
            list(range(1, 29)),
        )
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_start",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        # Navigation before the minimum or after the maximum month is ignored.
        await self.service.handle_inbound(
            self._callback_event("tgd:n:2026-12", callback_id="cb-before")
        )
        self.assertEqual(len(self.telegram.markup_edits), 1)
        await self.service.handle_inbound(
            self._callback_event("tgd:n:2028-01", callback_id="cb-max")
        )
        self.assertEqual(len(self.telegram.markup_edits), 2)
        self.assertEqual(
            [
                button["text"]
                for button in self.telegram.markup_edits[-1][2][
                    "inline_keyboard"
                ][0]
            ],
            ["◀", "2028年1月", "▶"],
        )
        await self.service.handle_inbound(
            self._callback_event("tgd:n:2028-02", callback_id="cb-after")
        )
        self.assertEqual(len(self.telegram.markup_edits), 2)

        # Noop, unknown and malformed callback data are answered then ignored.
        for callback_id, data in (
            ("cb-noop", "tgd:x"),
            ("cb-unknown", "tgd:z"),
            ("cb-bad-month", "tgd:n:2027-13"),
            ("cb-bad-day", "tgd:d:2027-02-30"),
        ):
            await self.service.handle_inbound(
                self._callback_event(data, callback_id=callback_id)
            )
            self.assertEqual(
                self.telegram.callback_answer_requests[-1], callback_id
            )
            self.assertEqual(len(self.telegram.markup_edits), 2)
            self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_start",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    def test_AC2_calendar_month_math_weekday_alignment_and_range_boundaries(
        self,
    ) -> None:
        self.assertEqual(
            _add_calendar_months(date(2026, 12, 22), 12),
            date(2027, 12, 22),
        )
        self.assertEqual(
            _add_calendar_months(date(2027, 1, 31), 12),
            date(2028, 1, 31),
        )
        self.assertEqual(
            _add_calendar_months(date(2027, 8, 31), 12),
            date(2028, 8, 31),
        )
        self.assertEqual(
            _add_calendar_months(date(2028, 2, 29), 12),
            date(2029, 2, 28),
        )

        january = _telegram_calendar_keyboard(
            date(2027, 1, 31), date(2027, 1, 1)
        )["inline_keyboard"]
        self.assertEqual(
            [button["text"] for button in january[2]],
            ["·", "·", "·", "·", "·", "1", "2"],
        )
        january_days = self._calendar_day_buttons(january)
        self.assertEqual(january_days["30"]["callback_data"], "tgd:x")
        self.assertEqual(
            january_days["31"]["callback_data"], "tgd:d:2027-01-31"
        )

        february_2028 = _telegram_calendar_keyboard(
            date(2028, 2, 29), date(2028, 2, 1)
        )["inline_keyboard"]
        february_2028_days = self._calendar_day_buttons(february_2028)
        self.assertEqual(february_2028_days["28"]["callback_data"], "tgd:x")
        self.assertEqual(
            february_2028_days["29"]["callback_data"],
            "tgd:d:2028-02-29",
        )

        february_2029 = _telegram_calendar_keyboard(
            date(2028, 2, 29), date(2029, 2, 1)
        )["inline_keyboard"]
        february_2029_days = self._calendar_day_buttons(february_2029)
        self.assertEqual(
            sorted(int(day) for day in february_2029_days), list(range(1, 29))
        )
        self.assertEqual(
            february_2029_days["28"]["callback_data"],
            "tgd:d:2029-02-28",
        )
        march_2029 = _telegram_calendar_keyboard(
            date(2028, 2, 29), date(2029, 3, 1)
        )["inline_keyboard"]
        for button in self._calendar_day_buttons(march_2029).values():
            self.assertEqual(button["callback_data"], "tgd:x")

    async def test_AC2_calendar_boundaries_in_callback_flow(self) -> None:
        self.clock = datetime(2028, 2, 29, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        await self.service.handle_inbound(self._tg_event("/dates"))
        february_2028 = self._calendar_day_buttons(
            self._calendar_rows(self._last_telegram_message())
        )
        self.assertEqual(february_2028["28"]["callback_data"], "tgd:x")
        self.assertEqual(
            february_2028["29"]["callback_data"], "tgd:d:2028-02-29"
        )
        # Out-of-range start dates are rejected even when forged by callback.
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2028-02-28", callback_id="cb-past")
        )
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2029-03-01", callback_id="cb-future")
        )
        self.assertEqual(len(self.telegram.replies), 1)
        self.assertEqual(len(self.telegram.markup_edits), 0)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_start",
        )
        # Max selectable date is today + 12 calendar months, clamped to Feb 28.
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2029-02-28", callback_id="cb-max")
        )
        self.assertEqual(len(self.telegram.replies), 2)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_end",
        )
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].date_start,
            date(2029, 2, 28),
        )
        self.assertIn(
            "出發日期：2029-02-28。", self._last_telegram_message().text
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

    async def test_AC3_AC4_calendar_selection_manual_input_and_stale_callbacks(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(
            self._callback_event(
                "tgd:d:2027-02-08", callback_id="cb-pick", message_id=77
            )
        )
        self.assertEqual(self.telegram.callback_answers, ["cb-pick"])
        self.assertEqual(
            self.telegram.markup_edits[-1],
            ("123", 77, {"inline_keyboard": []}),
        )
        end_message = self._last_telegram_message()
        self.assertEqual(
            end_message.text,
            "出發日期：2027-02-08。\n請選擇或回覆回程日期（YYYY-MM-DD）。",
        )
        self.assertEqual(
            self._keyboard_dates(end_message),
            [
                (date(2027, 2, 8) + timedelta(days=offset)).isoformat()
                for offset in range(14)
            ],
        )
        pending = self.service._pending_telegram_settings["telegram:123"]
        self.assertEqual(pending.action, "dates_end")
        self.assertEqual(pending.date_start, date(2027, 2, 8))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        # Duplicate/old callbacks during the end-date stage only answer.
        replies_before = len(self.telegram.replies)
        edits_before = len(self.telegram.markup_edits)
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2027-02-09", callback_id="cb-dup")
        )
        await self.service.handle_inbound(
            self._callback_event("tgd:n:2027-02", callback_id="cb-nav-stale")
        )
        self.assertEqual(
            self.telegram.callback_answers, ["cb-pick", "cb-dup", "cb-nav-stale"]
        )
        self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(len(self.telegram.markup_edits), edits_before)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_end",
        )

        # Manual end date beyond 14 days still works after callback selection.
        await self.service.handle_inbound(self._tg_event("2027-03-15"))
        saved = UserSearchSettings(
            date_start=date(2027, 2, 8), date_end=date(2027, 3, 15)
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), saved
        )
        success = self._last_telegram_message()
        self.assertEqual(
            success.text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-03-15。",
        )
        self.assertEqual(success.reply_markup, {"remove_keyboard": True})
        self.assertNotIn("telegram:123", self.service._pending_telegram_settings)

        # Stale callback after completion only answers.
        replies_before = len(self.telegram.replies)
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2027-02-10", callback_id="cb-done")
        )
        self.assertEqual(self.telegram.callback_answer_requests[-1], "cb-done")
        self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), saved
        )

        # Manual departure input works while the inline calendar is showing.
        self.store.clear_user_search_settings("telegram:123")
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("2027-04-01"))
        manual_end = self._last_telegram_message()
        self.assertIn("出發日期：2027-04-01。", manual_end.text)
        self.assertEqual(
            self._keyboard_dates(manual_end)[0], "2027-04-01"
        )
        self.assertEqual(
            self._keyboard_dates(manual_end)[-1], "2027-04-14"
        )
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].date_start,
            date(2027, 4, 1),
        )
        replies_before = len(self.telegram.replies)
        edits_before = len(self.telegram.markup_edits)
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2027-04-02", callback_id="cb-old-cal")
        )
        self.assertEqual(
            self.telegram.callback_answer_requests[-1], "cb-old-cal"
        )
        self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(len(self.telegram.markup_edits), edits_before)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].date_start,
            date(2027, 4, 1),
        )
        await self.service.handle_inbound(self._tg_event("2027-05-15"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 4, 1), date_end=date(2027, 5, 15)
            ),
        )

        # Invalid manual departure input still returns the existing error,
        # clears pending, and ignores stale calendar callbacks.
        self.store.clear_user_search_settings("telegram:123")
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("2026-12-31"))
        error = self._last_telegram_message()
        self.assertEqual(error.text, "出發日不得早於今天。")
        self.assertEqual(error.reply_markup, {"remove_keyboard": True})
        self.assertNotIn("telegram:123", self.service._pending_telegram_settings)
        replies_before = len(self.telegram.replies)
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2027-02-08", callback_id="cb-cancelled")
        )
        self.assertEqual(
            self.telegram.callback_answer_requests[-1], "cb-cancelled"
        )
        self.assertEqual(len(self.telegram.replies), replies_before)
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC5_callback_failures_are_logged_and_do_not_block_flow(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        self.telegram.fail_callback_answer_at = 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            await self.service.handle_inbound(
                self._callback_event("tgd:n:2027-02", callback_id="cb-answer-fail")
            )
        self.assertTrue(
            any("Telegram callback answer failed." in line for line in logs.output)
        )
        self.assertEqual(self.telegram.callback_answers, [])
        self.assertEqual(len(self.telegram.markup_edits), 1)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_start",
        )

        await self.service.handle_inbound(
            self._callback_event("tgd:n:2027-03", callback_id="cb-ok")
        )
        self.assertEqual(self.telegram.callback_answers, ["cb-ok"])
        self.assertEqual(
            [button["text"] for button in self.telegram.markup_edits[-1][2][
                "inline_keyboard"
            ][0]],
            ["◀", "2027年3月", "▶"],
        )

        self.telegram.fail_markup_edit_at = len(self.telegram.markup_edits) + 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            await self.service.handle_inbound(
                self._callback_event(
                    "tgd:d:2027-03-01",
                    callback_id="cb-edit-fail",
                    message_id=88,
                )
            )
        self.assertTrue(
            any(
                "Telegram calendar keyboard update failed." in line
                for line in logs.output
            )
        )
        self.assertEqual(
            self.telegram.callback_answers, ["cb-ok", "cb-edit-fail"]
        )
        end_message = self._last_telegram_message()
        self.assertIn("出發日期：2027-03-01。", end_message.text)
        self.assertEqual(
            self.service._pending_telegram_settings["telegram:123"].action,
            "dates_end",
        )
        await self.service.handle_inbound(self._tg_event("2027-03-10"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 3, 1), date_end=date(2027, 3, 10)
            ),
        )
        replies_before = len(self.telegram.replies)
        edits_before = len(self.telegram.markup_edits)
        await self.service.handle_inbound(
            self._callback_event("tgd:d:2027-03-02", callback_id="cb-no-pending")
        )
        self.assertEqual(
            self.telegram.callback_answer_requests[-1], "cb-no-pending"
        )
        self.assertEqual(len(self.telegram.replies), replies_before)
        self.assertEqual(len(self.telegram.markup_edits), edits_before)

    async def test_AC3_AC5_concurrent_navigation_and_selection_serialize(
        self,
    ) -> None:
        class GatedEditTelegramClient(FakeTelegramClient):
            def __init__(self) -> None:
                super().__init__()
                self.first_edit_started = asyncio.Event()
                self.release_first_edit = asyncio.Event()
                self.edit_calls = 0

            async def edit_message_reply_markup(
                self,
                chat_id: str,
                message_id: int,
                reply_markup: dict[str, object],
            ) -> None:
                self.edit_calls += 1
                if self.edit_calls == 1:
                    self.first_edit_started.set()
                    await self.release_first_edit.wait()
                await super().edit_message_reply_markup(
                    chat_id, message_id, reply_markup
                )

        gated = GatedEditTelegramClient()
        service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: gated}),
            self.store,
            clock=lambda: self.clock,
        )
        await service.handle_inbound(self._tg_event("/dates"))
        nav_task = asyncio.create_task(
            service.handle_inbound(
                self._callback_event(
                    "tgd:n:2027-02", callback_id="cb-nav", message_id=70
                )
            )
        )
        await asyncio.wait_for(gated.first_edit_started.wait(), timeout=1)
        select_task = asyncio.create_task(
            service.handle_inbound(
                self._callback_event(
                    "tgd:d:2027-02-08", callback_id="cb-select", message_id=70
                )
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        self.assertEqual(gated.edit_calls, 1)
        self.assertEqual(gated.markup_edits, [])
        self.assertEqual(
            service._pending_telegram_settings["telegram:123"].action,
            "dates_start",
        )
        self.assertEqual(len(gated.reply_requests), 1)
        gated.release_first_edit.set()
        await asyncio.wait_for(
            asyncio.gather(nav_task, select_task), timeout=1
        )
        self.assertEqual(len(gated.markup_edits), 2)
        self.assertEqual(
            [button["text"] for button in gated.markup_edits[0][2][
                "inline_keyboard"
            ][0]],
            ["◀", "2027年2月", "▶"],
        )
        self.assertEqual(
            gated.markup_edits[-1],
            ("123", 70, {"inline_keyboard": []}),
        )
        self.assertEqual(
            service._pending_telegram_settings["telegram:123"].action,
            "dates_end",
        )
        self.assertEqual(len(gated.reply_requests), 2)
        self.assertIn("出發日期：2027-02-08。", gated.reply_requests[-1][1][0].text)

    async def test_AC_A6_bare_dates_uses_date_keyboards_and_two_step_input(self) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        first = self._last_telegram_message()
        self.assertIsInstance(first, StatusMessage)
        self.assertIn("目前出發日期：2027-01-02", first.text)
        self.assertIn("回程日期：2027-01-09", first.text)
        self.assertIn("YYYY-MM-DD", first.text)
        self.assertNotIn("最多 14 天", first.text)
        self.assertNotIn("共 ", first.text)
        payload = message_payloads((first,))[0]
        markup = payload["reply_markup"]
        self.assertEqual(set(markup), {"inline_keyboard"})
        self.assertNotIn("keyboard", markup)
        calendar_rows = markup["inline_keyboard"]
        self.assertEqual(
            [button["text"] for button in calendar_rows[0]],
            ["◀", "2027年1月", "▶"],
        )
        self.assertEqual(
            [button["text"] for button in calendar_rows[1]],
            ["日", "一", "二", "三", "四", "五", "六"],
        )
        day_buttons = {
            button["text"]: button
            for row in calendar_rows[2:]
            for button in row
            if button["text"].isdigit()
        }
        self.assertEqual(sorted(int(day) for day in day_buttons), list(range(1, 32)))
        self.assertEqual(
            day_buttons["1"]["callback_data"], "tgd:d:2027-01-01"
        )
        self.assertEqual(
            day_buttons["31"]["callback_data"], "tgd:d:2027-01-31"
        )
        for row in calendar_rows:
            self.assertEqual(len(row), 7 if row is not calendar_rows[0] else 3)
            for button in row:
                self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        second = self._last_telegram_message()
        self.assertIn("出發日期：2027-02-08", second.text)
        self.assertIn("回程日期", second.text)
        self.assertIn("YYYY-MM-DD", second.text)
        self.assertNotIn("最多 14 天", second.text)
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
            "已將出發日期設為 2027-02-08、回程日期設為 2027-02-21。",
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

    async def test_AC_A6_dates_manual_input_accepts_over_14_days_beyond_buttons(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        # The quick keyboard for start 2027-02-08 only covers 02-08..02-21.
        buttons = self._keyboard_dates(self._last_telegram_message())
        self.assertEqual(buttons[0], "2027-02-08")
        self.assertEqual(buttons[-1], "2027-02-21")
        # Manual return date 2027-03-15 is outside the button range and
        # 36 days inclusive (> old 14-day cap).
        await self.service.handle_inbound(self._tg_event("2027-03-15"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 15)
            ),
        )
        saved_message = self._last_telegram_message()
        self.assertEqual(
            saved_message.text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-03-15。",
        )
        self.assertNotIn("14 天", saved_message.text)
        self.assertEqual(
            message_payloads((saved_message,))[0]["reply_markup"],
            {"remove_keyboard": True},
        )

        # Bare /dates shows the saved departure/return dates (no day count or
        # 14-day cap) and still uses the recent-14-day Reply keyboard.
        await self.service.handle_inbound(self._tg_event("/dates"))
        display = self._last_telegram_message()
        self.assertIn("目前出發日期：2027-02-08", display.text)
        self.assertIn("回程日期：2027-03-15", display.text)
        self.assertNotIn("天數", display.text)
        self.assertNotIn("14 天", display.text)
        self.assertNotIn("最多", display.text)
        display_markup = message_payloads((display,))[0]["reply_markup"]
        self.assertEqual(set(display_markup), {"inline_keyboard"})
        self.assertEqual(
            [button["text"] for button in display_markup["inline_keyboard"][0]],
            ["◀", "2027年1月", "▶"],
        )
        self.assertEqual(
            display_markup["inline_keyboard"][0][1]["callback_data"],
            "tgd:x",
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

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
            "已將出發日期設為 9999-12-18、回程日期設為 9999-12-31。",
        )

    async def test_AC8_invalid_date_format_clears_pending_and_removes_keyboard(
        self,
    ) -> None:
        cases = (
            (("/dates", "2027/02/08"), "日期格式需為 YYYY-MM-DD。"),
            (("/dates", "2027-02-30"), "日期格式需為 YYYY-MM-DD。"),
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
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC8_invalid_date_rules_clear_pending_and_remove_keyboard(
        self,
    ) -> None:
        cases = (
            (
                UserSearchSettings(destination="KIX"),
                ("/dates", "2027-02-21", "2027-02-08"),
                "出發日不得晚於回程日。",
            ),
            (
                UserSearchSettings(destination="KIX"),
                ("/dates", "2026-12-31", "2027-01-05"),
                "出發日不得早於今天。",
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
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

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

        await self.service.handle_inbound(
            self._tg_event("/dates 2027-02-08 2027-03-01")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 3, 1)),
        )
        dates_reply = self._last_telegram_message()
        self.assertEqual(
            dates_reply.text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-03-01。",
        )
        self.assertNotIn("14 天", dates_reply.text)
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-03-15"))
        self.assertEqual(len(self.telegram.replies), reply_count)

        await self.service.handle_inbound(
            self._tg_event("/airlines toggle ci")
        )
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(
            settings.airlines, ("BR", "CX", "IT", "JL", "JX")
        )
        self.assertIn("目前航空公司", self._last_telegram_message().text)
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("HO"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "CX", "IT", "JL", "JX"),
        )

        cases = (
            ("/dates 2027-02-08", TELEGRAM_DATE_USAGE_MESSAGE),
            ("/destination A B C", TELEGRAM_DESTINATION_USAGE_MESSAGE),
            ("/airlines unknown", TELEGRAM_AIRLINES_USAGE_MESSAGE),
            ("/airlines toggle C", TELEGRAM_INVALID_AIRLINE_MESSAGE),
            ("/airlines add CI", TELEGRAM_AIRLINES_USAGE_MESSAGE),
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
        # Slash cancels pending dates_start and executes the destination command.
        await self.service.handle_inbound(self._tg_event("/dates"))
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
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX"),
        )

        # Slash cancels pending and executes /query.
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("/query"))
        self.assertEqual(
            self._last_telegram_message().text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.telegram.pushes), 1)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").date_start
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(self.telegram.replies), reply_count)

        # Slash cancels pending and executes /reset.
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("/reset"))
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

        # Welcome cancels pending.
        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event(kind="welcome"))
        self.assertIn("歡迎", self._last_telegram_message().text)
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").date_start
        )

        # Unknown slash cancels pending silently and is itself ignored.
        await self.service.handle_inbound(self._tg_event("/dates"))
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("/foo"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").date_start
        )

        # Removed /days slash still cancels pending, silently.
        await self.service.handle_inbound(self._tg_event("/dates"))
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("/days 6"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").date_start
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
        await self.service.handle_inbound(self._tg_event("/dates", chat_id="123"))
        await self.service.handle_inbound(self._tg_event("2027-02-08", chat_id="456"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(self._tg_event("2027-02-08", chat_id="123"))
        self.assertIn("回程日期", self._last_telegram_message().text)
        await self.service.handle_inbound(self._tg_event("2027-02-21", chat_id="123"))
        saved = UserSearchSettings(
            date_start=date(2027, 2, 8), date_end=date(2027, 2, 21)
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), saved
        )

        await self.service.handle_inbound(self._tg_event("/dates", chat_id="123"))
        restarted_telegram = FakeTelegramClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: restarted_telegram}),
            self.store,
            clock=lambda: self.clock,
        )
        await restarted.handle_inbound(self._tg_event("2027-03-01", chat_id="123"))
        self.assertEqual(restarted_telegram.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), saved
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
            service.handle_inbound(self._tg_event("/airlines add"))
        )
        try:
            await asyncio.wait_for(gated.first_reply_started.wait(), timeout=1)
            input_task = asyncio.create_task(
                service.handle_inbound(self._tg_event("9c"))
            )
            await asyncio.wait_for(gated.second_reply_done.wait(), timeout=1)
            self.assertIn(
                "9C",
                self.store.get_user_search_settings("telegram:123").airlines
                or (),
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

        for action in ("/destination", "/airlines add", "/dates"):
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
        await self.service.handle_inbound(self._line_event("/destination"))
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

        await self.service.handle_inbound(self._line_event("/airlines"))
        reply = self.line.replies[-1][1]
        self.assertIn("目前航空公司", reply.text)
        self.assertIn("目前航空公司：BR、CI、CX、IT、JL、JX", reply.text)
        self.assertIsNone(reply.reply_markup)
        self.assertIsNone(reply.line_date_picker)
        self.assertIsNotNone(reply.line_menu)
        await self.service.handle_inbound(
            self._line_event("/airlines toggle ci")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("BR", "CX", "IT", "JL", "JX"),
        )
        self.assertIn("目前航空公司", self.line.replies[-1][1].text)
        await self.service.handle_inbound(self._line_event("/airlines add"))
        self.assertEqual(self.line.replies[-1][1].text, AIRLINES_ADD_PROMPT)
        await self.service.handle_inbound(self._line_event("9c"))
        self.assertIn(
            "9C",
            self.store.get_user_search_settings("line:U-1").airlines or (),
        )

        await self.service.handle_inbound(self._line_event("/dates"))
        reply = self.line.replies[-1][1]
        self.assertIn("目前出發日期", reply.text)
        self.assertIn("YYYY-MM-DD", reply.text)
        self.assertIsNone(reply.reply_markup)
        self.assertIsNotNone(reply.line_date_picker)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-1").date_start
        )
        end_picker = self.line.replies[-1][1].line_date_picker
        self.assertIsNotNone(end_picker)
        await self.service.handle_inbound(self._line_event("2027-03-01"))
        settings = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 3, 1)),
        )

        await self.service.handle_inbound(self._line_event("/destination kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)


class TelegramAirlinesSettingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name),
            airlines=("CI", "BR", "JL"),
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

    def _keyboard_buttons(self, message) -> list[str]:
        payload = message_payloads((message,))[0]
        markup = payload["reply_markup"]
        self.assertNotIn("inline_keyboard", markup)
        self.assertTrue(markup["one_time_keyboard"])
        self.assertTrue(markup["resize_keyboard"])
        self.assertTrue(
            all(len(row) <= 2 for row in markup["keyboard"])  # type: ignore[index]
        )
        return [
            button["text"]
            for row in markup["keyboard"]  # type: ignore[index]
            for button in row
        ]

    async def test_AC_A7_airlines_menu_payload_toggle_and_custom_codes(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/airlines"))
        menu = self._last_telegram_message()
        self.assertIsInstance(menu, StatusMessage)
        self.assertIn("目前航空公司：BR、CI、JL", menu.text)
        self.assertIn("至少保留 1 家", menu.text)
        expected_buttons = [
            "/airlines toggle BR",
            "/airlines toggle CI",
            "/airlines toggle JL",
            "/airlines add",
            "/airlines reset",
        ]
        self.assertEqual(self._keyboard_buttons(menu), expected_buttons)
        payload = message_payloads((menu,))[0]
        self.assertNotIn("parse_mode", payload)
        self.assertNotIn("inline_keyboard", payload["reply_markup"])
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(self.provider.plans, [])

        # Toggle an enabled default airline off: menu and persisted override update.
        await self.service.handle_inbound(self._tg_event("/airlines toggle CI"))
        menu = self._last_telegram_message()
        self.assertIn("目前航空公司：BR、JL", menu.text)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "JL"),
        )
        self.assertEqual(self._keyboard_buttons(menu), expected_buttons)
        self.assertEqual(
            self.service.effective_criteria(
                Recipient(TELEGRAM_CHANNEL, "123")
            ).airlines,
            ("BR", "JL"),
        )

        # Lowercase code toggles CI back on.
        await self.service.handle_inbound(self._tg_event("/airlines toggle ci"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "CI", "JL"),
        )
        self.assertIn(
            "目前航空公司：BR、CI、JL", self._last_telegram_message().text
        )

        # AC-A20: custom code appears in the menu with a toggle/remove button.
        await self.service.handle_inbound(self._tg_event("/airlines toggle 9c"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI", "JL"),
        )
        menu = self._last_telegram_message()
        self.assertIn("目前航空公司：9C、BR、CI、JL", menu.text)
        self.assertEqual(
            self._keyboard_buttons(menu),
            [
                "/airlines toggle 9C",
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )

        # Pressing the custom code's toggle button removes it again.
        await self.service.handle_inbound(self._tg_event("/airlines toggle 9C"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "CI", "JL"),
        )
        menu = self._last_telegram_message()
        self.assertIn("目前航空公司：BR、CI、JL", menu.text)
        self.assertEqual(self._keyboard_buttons(menu), expected_buttons)

    async def test_AC_A7_reset_per_user_and_channel_isolation(self) -> None:
        await self.service.handle_inbound(self._tg_event("/airlines toggle ci"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "JL"),
        )

        # Another Telegram user still sees the config default.
        await self.service.handle_inbound(
            self._tg_event("/airlines", chat_id="456")
        )
        self.assertIn(
            "目前航空公司：BR、CI、JL", self._last_telegram_message().text
        )
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:456").airlines
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "JL"),
        )

        # The LINE user has an independent override.
        await self.service.handle_inbound(
            self._line_event("/airlines toggle br")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("CI", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "JL"),
        )

        # /airlines reset only resets the Telegram user back to config defaults.
        await self.service.handle_inbound(self._tg_event("/airlines reset"))
        menu = self._last_telegram_message()
        self.assertTrue(
            menu.text.startswith(
                "已將航空公司清單重設為預設。\n目前航空公司：BR、CI、JL"
            )
        )
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").airlines
        )
        self.assertEqual(
            self.service.effective_criteria(
                Recipient(TELEGRAM_CHANNEL, "123")
            ).airlines,
            ("BR", "CI", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("CI", "JL"),
        )

    async def test_AC_A7_airlines_override_persists_across_restart(self) -> None:
        await self.service.handle_inbound(self._tg_event("/airlines toggle ci"))
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "JL"),
        )
        restarted_telegram = FakeTelegramClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: restarted_telegram}),
            self.store,
            clock=lambda: self.clock,
        )
        await restarted.handle_inbound(self._tg_event("/airlines"))
        menu = restarted_telegram.replies[-1][1]
        self.assertIn("目前航空公司：BR、JL", menu.text)
        self.assertEqual(
            self._keyboard_buttons(menu),
            [
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )
        self.assertEqual(
            restarted.effective_criteria(
                Recipient(TELEGRAM_CHANNEL, "123")
            ).airlines,
            ("BR", "JL"),
        )

    async def test_AC_A8_airlines_add_prompt_normalizes_custom_codes(self) -> None:
        await self.service.handle_inbound(self._tg_event("/airlines add"))
        prompt = self._last_telegram_message()
        self.assertIsInstance(prompt, StatusMessage)
        self.assertEqual(prompt.text, AIRLINES_ADD_PROMPT)
        payload = message_payloads((prompt,))[0]
        self.assertNotIn("parse_mode", payload)
        self.assertTrue(payload["reply_markup"]["force_reply"])
        self.assertIn(
            "2碼", payload["reply_markup"]["input_field_placeholder"]
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("9c"))
        menu = self._last_telegram_message()
        self.assertIn("已新增航空公司 9C。", menu.text)
        self.assertIn("目前航空公司：9C、BR、CI、JL", menu.text)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI", "JL"),
        )
        self.assertEqual(
            self._keyboard_buttons(menu),
            [
                "/airlines toggle 9C",
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )

        # Pending is consumed; the next plain message is ignored.
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("HO"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # " ci " is trimmed/upper-cased and already present: no duplicate.
        await self.service.handle_inbound(self._tg_event("/airlines add"))
        await self.service.handle_inbound(self._tg_event(" ci "))
        menu = self._last_telegram_message()
        self.assertIn("航空公司 CI 已在清單中。", menu.text)
        self.assertIn("目前航空公司：9C、BR、CI、JL", menu.text)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # Another arbitrary valid code is normalized and appended.
        await self.service.handle_inbound(self._tg_event("/airlines add"))
        await self.service.handle_inbound(self._tg_event("ho"))
        self.assertIn(
            "目前航空公司：9C、BR、CI、HO、JL",
            self._last_telegram_message().text,
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("9C", "BR", "CI", "HO", "JL"),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC_A8_invalid_airline_clears_pending_and_preserves_list(
        self,
    ) -> None:
        for raw in ("C", "C1X", "!!", "長榮航空", "C 1"):
            with self.subTest(raw=raw):
                await self.service.handle_inbound(self._tg_event("/airlines add"))
                await self.service.handle_inbound(self._tg_event(raw))
                message = self._last_telegram_message()
                self.assertEqual(message.text, "航空公司代碼需為 2 碼英數。")
                self.assertNotIn(
                    "reply_markup", message_payloads((message,))[0]
                )
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
                reply_count = len(self.telegram.replies)
                await self.service.handle_inbound(self._tg_event("9C"))
                self.assertEqual(len(self.telegram.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("telegram:123"),
                    UserSearchSettings(),
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock.date()), 0)

    async def test_AC_A8_slash_cancels_airline_add_pending(self) -> None:
        await self.service.handle_inbound(self._tg_event("/airlines add"))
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
        await self.service.handle_inbound(self._tg_event("9C"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX"),
        )

        # Removed /days slash also cancels pending silently.
        await self.service.handle_inbound(self._tg_event("/airlines add"))
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("/days 6"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        await self.service.handle_inbound(self._tg_event("9C"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX"),
        )

        # A recognized slash command cancels pending and runs normally.
        await self.service.handle_inbound(self._tg_event("/airlines add"))
        await self.service.handle_inbound(self._tg_event("/airlines toggle br"))
        self.assertIn(
            "目前航空公司：CI、JL", self._last_telegram_message().text
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX", airlines=("CI", "JL")),
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("HO"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(destination="KIX", airlines=("CI", "JL")),
        )

    async def test_AC_A8_airline_add_pending_is_per_user_and_lost_on_restart(
        self,
    ) -> None:
        await self.service.handle_inbound(self._tg_event("/airlines add"))
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(
            self._tg_event("9c", chat_id="456")
        )
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(self._tg_event("ho", chat_id="123"))
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertIn("HO", settings.airlines or ())
        self.assertNotIn("9C", settings.airlines or ())

        await self.service.handle_inbound(self._tg_event("/airlines add"))
        restarted_telegram = FakeTelegramClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: restarted_telegram}),
            self.store,
            clock=lambda: self.clock,
        )
        await restarted.handle_inbound(self._tg_event("9c", chat_id="123"))
        self.assertEqual(restarted_telegram.replies, [])
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertNotIn("9C", settings.airlines or ())
        self.assertIn("HO", settings.airlines or ())

    async def test_AC_A7_AC_A20_cannot_remove_last_airline_and_reset_restores_defaults(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(airlines=("9C",)),
            self.clock,
        )
        await self.service.handle_inbound(self._tg_event("/airlines toggle 9C"))
        message = self._last_telegram_message()
        self.assertEqual(message.text, AIRLINES_AT_LEAST_ONE_MESSAGE)
        self.assertNotIn("reply_markup", message_payloads((message,))[0])
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("9C",),
        )

        # Menu still lists the custom code first and all config toggles.
        await self.service.handle_inbound(self._tg_event("/airlines"))
        menu = self._last_telegram_message()
        self.assertIn("目前航空公司：9C", menu.text)
        self.assertEqual(
            self._keyboard_buttons(menu),
            [
                "/airlines toggle 9C",
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )

        # Reset restores config defaults and drops 9C.
        await self.service.handle_inbound(self._tg_event("/airlines reset"))
        menu = self._last_telegram_message()
        self.assertIn("已將航空公司清單重設為預設。", menu.text)
        self.assertIn("目前航空公司：BR、CI、JL", menu.text)
        self.assertIsNone(
            self.store.get_user_search_settings("telegram:123").airlines
        )
        self.assertEqual(
            self._keyboard_buttons(menu),
            [
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )

        # The config default list cannot be emptied either.
        await self.service.handle_inbound(
            self._tg_event("/airlines toggle BR", chat_id="456")
        )
        await self.service.handle_inbound(
            self._tg_event("/airlines toggle JL", chat_id="456")
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456").airlines,
            ("CI",),
        )
        await self.service.handle_inbound(
            self._tg_event("/airlines toggle CI", chat_id="456")
        )
        self.assertEqual(
            self._last_telegram_message().text, AIRLINES_AT_LEAST_ONE_MESSAGE
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456").airlines,
            ("CI",),
        )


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
                    "message": {"id": "m1", "type": "text", "text": "/destination kix"},
                },
                settings,
                store,
            )
            tg_event = normalize_update(
                {
                    "update_id": 1,
                    "message": {"chat": {"id": 123, "type": "private"}, "text": "/destination kix"},
                },
                settings,
            )
            self.assertIsNotNone(line_event)
            self.assertIsNotNone(tg_event)
            assert line_event is not None and tg_event is not None
            self.assertEqual(line_event.kind, "message")
            self.assertEqual(tg_event.kind, "message")
            self.assertEqual(line_event.text, "/destination kix")
            self.assertEqual(tg_event.text, "/destination kix")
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
        event = normalize_update(self._update(text="/query", chat_id=123), self.settings)
        assert event is not None
        self.assertEqual(event.recipient.user_id, "123")


    def test_AC5_callback_query_normalizes_private_chat_only(self) -> None:
        update = {
            "update_id": 5,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 123},
                "data": "tgd:d:2027-02-08",
                "message": {
                    "message_id": 50,
                    "chat": {"id": 123, "type": "private"},
                },
            },
        }
        event = normalize_update(update, self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "callback")
        self.assertEqual(event.recipient, Recipient(TELEGRAM_CHANNEL, "123"))
        self.assertIsNotNone(event.target)
        assert event.target is not None
        self.assertEqual(event.target.channel, TELEGRAM_CHANNEL)
        self.assertEqual(event.target.key, "123")
        self.assertEqual(event.callback_query_id, "cb-1")
        self.assertEqual(event.callback_message_id, 50)
        self.assertEqual(event.callback_data, "tgd:d:2027-02-08")

    def test_AC5_malformed_or_non_private_callback_queries_are_ignored(self) -> None:
        def valid() -> dict:
            return {
                "update_id": 5,
                "callback_query": {
                    "id": "cb-1",
                    "from": {"id": 123},
                    "data": "tgd:d:2027-02-08",
                    "message": {
                        "message_id": 50,
                        "chat": {"id": 123, "type": "private"},
                    },
                },
            }

        mutations = (
            lambda c: c.update({"id": ""}),
            lambda c: c.update({"id": "   "}),
            lambda c: c.update({"id": 7}),
            lambda c: c.pop("id"),
            lambda c: c.pop("from"),
            lambda c: c.update({"from": {}}),
            lambda c: c.update({"from": {"id": None}}),
            lambda c: c.update({"from": {"id": True}}),
            lambda c: c.update({"from": {"id": ""}}),
            lambda c: c.update({"data": ""}),
            lambda c: c.update({"data": 123}),
            lambda c: c.pop("data"),
            lambda c: c.pop("message"),
            lambda c: c.update({"message": []}),
            lambda c: c["message"].pop("chat"),
            lambda c: c["message"]["chat"].update({"type": "group"}),
            lambda c: c["message"]["chat"].pop("type"),
            lambda c: c["message"]["chat"].update({"id": None}),
            lambda c: c["message"]["chat"].update({"id": True}),
            lambda c: c["message"]["chat"].update({"id": "  "}),
            lambda c: c["message"].pop("message_id"),
            lambda c: c["message"].update({"message_id": True}),
            lambda c: c["message"].update({"message_id": "50"}),
        )
        for mutate in mutations:
            update = valid()
            mutate(update["callback_query"])
            with self.subTest(update=update):
                self.assertIsNone(normalize_update(update, self.settings))
        self.assertIsNone(
            normalize_update({"update_id": 5, "callback_query": []}, self.settings)
        )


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
            {"command": "dates", "description": "查看或設定出發與回程日期"},
            {"command": "destination", "description": "查看或設定目的地（3碼IATA）"},
            {"command": "airlines", "description": "查看或設定航空公司清單"},
            {"command": "notify", "description": "查看或設定每日推播（HH:MM／off）"},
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
        command_names = [item["command"] for item in expected_commands]
        self.assertEqual(
            command_names,
            [
                "start",
                "query",
                "dates",
                "destination",
                "airlines",
                "notify",
                "reset",
            ],
        )
        self.assertNotIn("days", command_names)
        self.assertIn("airlines", command_names)
        notify_item = next(
            item for item in expected_commands if item["command"] == "notify"
        )
        self.assertIn("推播", notify_item["description"])
        self.assertIn("HH:MM", notify_item["description"])

    async def test_AC6_get_updates_allows_callbacks_and_long_poll_timeout(
        self,
    ) -> None:
        requests: list[tuple[str, dict]] = []
        timeouts: list[dict[str, float | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(
                (request.url.path, json.loads(request.content))
            )
            timeouts.append(request.extensions["timeout"])
            return httpx.Response(200, json={"ok": True, "result": []})

        client = HttpTelegramClient(
            "test-token", transport=httpx.MockTransport(handler)
        )
        try:
            self.assertEqual(await client.get_updates(0), [])
            self.assertEqual(await client.get_updates(7, timeout=20), [])
        finally:
            await client.close()
        self.assertEqual(
            requests,
            [
                (
                    "/bottest-token/getUpdates",
                    {
                        "timeout": 50,
                        "allowed_updates": ["message", "callback_query"],
                    },
                ),
                (
                    "/bottest-token/getUpdates",
                    {
                        "timeout": 20,
                        "allowed_updates": ["message", "callback_query"],
                        "offset": 7,
                    },
                ),
            ],
        )
        for timeout_values in timeouts:
            self.assertEqual(timeout_values["connect"], 10.0)
            self.assertEqual(timeout_values["write"], 10.0)
            self.assertEqual(timeout_values["pool"], 10.0)
        self.assertEqual(timeouts[0]["read"], 60.0)
        self.assertEqual(timeouts[1]["read"], 30.0)

    async def test_AC5_answer_callback_and_edit_markup_payloads(
        self,
    ) -> None:
        requests: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(
                (request.url.path, json.loads(request.content))
            )
            return httpx.Response(200, json={"ok": True, "result": True})

        client = HttpTelegramClient(
            "test-token", transport=httpx.MockTransport(handler)
        )
        try:
            await client.answer_callback_query("cb-1")
            await client.edit_message_reply_markup(
                "123", 50, {"inline_keyboard": []}
            )
        finally:
            await client.close()
        self.assertEqual(
            requests,
            [
                (
                    "/bottest-token/answerCallbackQuery",
                    {"callback_query_id": "cb-1"},
                ),
                (
                    "/bottest-token/editMessageReplyMarkup",
                    {
                        "chat_id": "123",
                        "message_id": 50,
                        "reply_markup": {"inline_keyboard": []},
                    },
                ),
            ],
        )

    async def test_AC_A13_http_push_sends_each_page_as_separate_send_message(
        self,
    ) -> None:
        sent: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "result": True})

        client = HttpTelegramClient(
            "test-token", transport=httpx.MockTransport(handler)
        )
        offers = make_offers(12)
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 3)
        try:
            await client.push("123", messages)
        finally:
            await client.close()
        self.assertEqual(len(sent), 3)
        expected_payloads = message_payloads(messages)
        for (path, payload), expected in zip(sent, expected_payloads):
            self.assertEqual(path, "/bottest-token/sendMessage")
            self.assertEqual(payload, {"chat_id": "123", **expected})
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertNotIn("reply_markup", payload)
            self.assertLessEqual(
                len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS
            )
        self.assertEqual(
            sum(
                payload["text"].count("✈️ 低價機票提醒")
                for _, payload in sent
            ),
            12,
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
            for call in (
                client.set_my_commands,
                lambda: client.get_updates(0),
                lambda: client.answer_callback_query("cb-1"),
                lambda: client.edit_message_reply_markup(
                    "123", 50, {"inline_keyboard": []}
                ),
            ):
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

    async def test_AC5_poller_dispatches_callbacks_and_skips_malformed(
        self,
    ) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(Path(temp_dir.name))
        store = NotificationStore(":memory:")
        service = FakeService()
        client = FakeUpdatesClient(
            [
                [
                    {
                        "update_id": 10,
                        "message": {
                            "chat": {"id": 123, "type": "private"},
                            "text": "/dates",
                        },
                    },
                    {
                        "update_id": 11,
                        "callback_query": {
                            "id": "cb-1",
                            "from": {"id": 123},
                            "data": "tgd:d:2027-02-08",
                            "message": {
                                "message_id": 50,
                                "chat": {"id": 123, "type": "private"},
                            },
                        },
                    },
                    {
                        "update_id": 12,
                        "callback_query": {
                            "id": "cb-group",
                            "from": {"id": 123},
                            "data": "tgd:d:2027-02-08",
                            "message": {
                                "message_id": 51,
                                "chat": {"id": 123, "type": "group"},
                            },
                        },
                    },
                    {
                        "update_id": 13,
                        "callback_query": {"id": "cb-bad"},
                    },
                ]
            ]
        )
        poller = TelegramPoller(settings, client, service, store)  # type: ignore[arg-type]
        try:
            await poller.start()
            for _ in range(100):
                if len(service.events) >= 2:
                    break
                await asyncio.sleep(0)
            await asyncio.wait_for(client.commands_done.wait(), timeout=1)
            self.assertEqual(store.get_telegram_offset(), 14)
            self.assertEqual([event.kind for event in service.events], ["message", "callback"])
            callback_event = service.events[1]
            self.assertEqual(callback_event.callback_query_id, "cb-1")
            self.assertEqual(callback_event.callback_message_id, 50)
            self.assertEqual(callback_event.callback_data, "tgd:d:2027-02-08")
            self.assertEqual(callback_event.recipient, Recipient(TELEGRAM_CHANNEL, "123"))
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
            store.save_notify_setting(key, "09:00", NOW.date(), NOW)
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
            self.assertNotIn("reply_markup", telegram_payload)
            self.assertIn(
                '<a href="https://www.google.com/travel/flights/search?tfs=test">'
                "2027-02-08｜台灣虎航｜來回總價 NT$16,780</a>",
                telegram_payload["text"],
            )

            line_payload = _message_objects(line.push_requests[0][1])[0]
            self.assertEqual(line_payload["type"], "flex")
            self.assertEqual(line_payload["contents"]["type"], "carousel")
            self.assertEqual(
                line_payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )
            line_action = line_payload["contents"]["contents"][0]["footer"][
                "contents"
            ][0]["action"]
            self.assertEqual(line_action["type"], "uri")
            self.assertEqual(line_action["label"], "查看 Google Flights")
            self.assertTrue(
                line_action["uri"].startswith("https://www.google.com/")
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
                store.save_notify_setting(key, "09:00", NOW.date(), NOW)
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
        for key in ("line:U-a", "telegram:123"):
            store.save_user_search_settings(
                key,
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                ),
                NOW,
            )
            store.save_notify_setting(key, "09:00", NOW.date(), NOW)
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

    async def test_AC_A13_daily_push_splits_20_offers_into_four_messages(
        self,
    ) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name), telegram_bot_token="test-token"
        )
        store = NotificationStore(":memory:")
        register_recipients(store, telegram=("123",), now=NOW)
        store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
            ),
            NOW,
        )
        store.save_notify_setting("telegram:123", "09:00", NOW.date(), NOW)
        offers = make_offers(20)
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=offers),)
        )
        telegram = FakeTelegramClient()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter({TELEGRAM_CHANNEL: telegram}),
            store,
            clock=lambda: NOW,
        )
        try:
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, "notified")
            self.assertEqual(result.matches, 20)
            self.assertEqual(len(telegram.push_requests), 1)
            messages = telegram.push_requests[0][1]
            self.assertEqual(len(messages), 4)
            self.assertTrue(
                all(isinstance(message, CarouselMessage) for message in messages)
            )
            self.assertEqual(
                [len(message.offers) for message in messages],  # type: ignore[union-attr]
                [5, 5, 5, 5],
            )
            delivered = [
                offer for message in messages for offer in message.offers  # type: ignore[union-attr]
            ]
            self.assertEqual(delivered, list(offers))
            payloads = message_payloads(messages)
            for message, payload in zip(messages, payloads):
                self.assertEqual(payload["parse_mode"], "HTML")
                self.assertNotIn("reply_markup", payload)
                text = str(payload["text"])
                self.assertLessEqual(len(text), TELEGRAM_MAX_TEXT_CHARS)
                self.assertNotIn("⚠️", text)
                parser = _HtmlStructureParser()
                parser.feed(text)
                self.assertEqual(
                    parser.tags.count("a"),
                    len(message.offers),  # type: ignore[union-attr]
                )
                self.assertEqual(
                    parser.tags.count("blockquote"),
                    len(message.offers),  # type: ignore[union-attr]
                )
        finally:
            store.close()
            temp_dir.cleanup()

    async def test_AC_A14_daily_push_all_failed_sends_nothing(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        settings = make_settings(
            Path(temp_dir.name), telegram_bot_token="test-token"
        )
        store = NotificationStore(":memory:")
        register_recipients(store, line=("U-a",), telegram=("123",), now=NOW)
        for key in ("line:U-a", "telegram:123"):
            store.save_user_search_settings(
                key,
                UserSearchSettings(
                    date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
                ),
                NOW,
            )
            store.save_notify_setting(key, "09:00", NOW.date(), NOW)
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    status="error",
                    error_message="upstream exploded",
                ),
            )
        )
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter({LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}),
            store,
            clock=lambda: NOW,
        )
        try:
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, "provider_error")
            self.assertEqual(line.push_requests, [])
            self.assertEqual(telegram.push_requests, [])
        finally:
            store.close()
            temp_dir.cleanup()


class _NotifyTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.clock_value = datetime(
            2026, 12, 14, 8, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        self._stores: list[NotificationStore] = []
        self._services: list[TravelBotService] = []
        (
            self.service,
            self.provider,
            self.line,
            self.telegram,
            self.store,
        ) = self._new_environment()

    async def asyncTearDown(self) -> None:
        for service in self._services:
            await service.close()
        for store in self._stores:
            store.close()
        self.temp_dir.cleanup()

    def _new_environment(
        self,
        *,
        provider=None,
        line=None,
        telegram=None,
        daily_search_limit: int = 10,
        rate_limit_max_queries: int = 10,
    ):
        settings = make_settings(
            Path(self.temp_dir.name),
            telegram_bot_token="test-token",
            daily_search_limit=daily_search_limit,
            rate_limit_max_queries=rate_limit_max_queries,
        )
        store = NotificationStore(":memory:")
        self._stores.append(store)
        if provider is None:
            provider = FakeFlightProvider(
                (
                    make_date_result(
                        date(2027, 2, 8), offers=(make_offer(),)
                    ),
                )
            )
        line = line if line is not None else FakeLineClient()
        telegram = (
            telegram if telegram is not None else FakeTelegramClient()
        )
        service = TravelBotService(
            settings,
            provider,
            TransportRouter(
                {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
            ),
            store,
            clock=lambda: self.clock_value,
        )
        self._services.append(service)
        return service, provider, line, telegram, store

    def _tg_event(
        self, text: str = "", *, kind: str = "message", chat_id: str = "123"
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, chat_id),
            target=ReplyTarget(chat_id, channel=TELEGRAM_CHANNEL),
            kind=kind,
            text=text,
        )

    def _line_event(
        self, text: str = "", *, kind: str = "message", user: str = "U-a"
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(LINE_CHANNEL, user),
            target=ReplyTarget(f"line-reply-{user}", channel=LINE_CHANNEL),
            kind=kind,
            text=text,
        )

    def _last_telegram_text(self) -> str:
        message = self.telegram.replies[-1][1]
        self.assertIsInstance(message, StatusMessage)
        return message.text  # type: ignore[union-attr]

    def _last_line_text(self) -> str:
        message = self.line.replies[-1][1]
        self.assertIsInstance(message, StatusMessage)
        return message.text  # type: ignore[union-attr]

    @staticmethod
    def _save_search_settings(
        store: NotificationStore,
        key: str,
        *,
        destination: str = "FUK",
        date_start: date = date(2027, 2, 8),
        date_end: date = date(2027, 2, 13),
        airlines: tuple[str, ...] | None = None,
    ) -> None:
        store.save_user_search_settings(
            key,
            UserSearchSettings(
                destination=destination,
                date_start=date_start,
                date_end=date_end,
                airlines=airlines,
            ),
            datetime(2026, 12, 14, 8, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )


class NotifySettingsCommandTests(_NotifyTestBase):
    async def test_AC_B1_default_disabled_blocks_daily_push_but_not_query(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        self.store.register_recipient("line", "U-old", self.clock_value)
        self._save_search_settings(self.store, "line:U-old")

        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(self._last_telegram_text(), "目前每日推播：關閉")
        self._save_search_settings(self.store, "telegram:123")
        await self.service.handle_inbound(self._line_event("/notify"))
        self.assertEqual(self._last_line_text(), "目前每日推播：關閉")
        self._save_search_settings(self.store, "line:U-a")

        for key in ("line:U-old", "line:U-a", "telegram:123"):
            with self.subTest(key=key):
                self.assertEqual(
                    self.store.get_notify_setting(key),
                    UserNotifySettings(),
                )

        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock_value.date()), 0)
        self.assertEqual(self.store.recent_search_count(self.clock_value, 60), 0)
        self.assertEqual(self.line.push_requests, [])
        self.assertEqual(self.telegram.push_requests, [])

        tick_result = await self.service.tick_due_notifications()
        self.assertEqual(tick_result.status, "no_due_users")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(
            self.store.list_recipients(),
            (
                ("line", "U-old"),
                ("telegram", "123"),
                ("line", "U-a"),
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-old").date_start,
            date(2027, 2, 8),
        )

        # /query immediate queries are unaffected by the notify switch.
        await self.service.handle_inbound(self._tg_event("/query"))
        self.assertEqual(
            self._last_telegram_text(), QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.telegram.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(self.clock_value.date()), 1)
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )

    async def test_AC_B2_notify_command_lifecycle_persistence_and_restart(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(self._last_telegram_text(), "目前每日推播：關閉")

        await self.service.handle_inbound(self._tg_event("/notify 09:00"))
        self.assertEqual(
            self._last_telegram_text(), "已開啟每日推播：每日 09:00。"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 15),
            ),
        )
        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(
            self._last_telegram_text(), "目前每日推播：開啟（每日 09:00）"
        )

        await self.service.handle_inbound(self._tg_event("/notify 21:30"))
        self.assertEqual(
            self._last_telegram_text(), "已開啟每日推播：每日 21:30。"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2026, 12, 14),
            ),
        )
        await self.service.handle_inbound(
            self._tg_event("/notify@mybot")
        )
        self.assertEqual(
            self._last_telegram_text(), "目前每日推播：開啟（每日 21:30）"
        )
        await self.service.handle_inbound(
            self._tg_event("/notify@mybot 06:45")
        )
        self.assertEqual(
            self._last_telegram_text(), "已開啟每日推播：每日 06:45。"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="06:45",
                start_date=date(2026, 12, 15),
            ),
        )

        await self.service.handle_inbound(self._tg_event("/notify off"))
        self.assertEqual(
            self._last_telegram_text(), "已關閉每日推播。"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(self._last_telegram_text(), "目前每日推播：關閉")

        await self.service.handle_inbound(self._tg_event("/notify 10:00"))
        restarted_telegram = FakeTelegramClient()
        restarted = TravelBotService(
            self.service.settings,
            self.provider,
            TransportRouter({TELEGRAM_CHANNEL: restarted_telegram}),
            self.store,
            clock=lambda: self.clock_value,
        )
        self._services.append(restarted)
        await restarted.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(
            restarted_telegram.replies[-1][1].text,
            "目前每日推播：開啟（每日 10:00）",
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123").daily_time,
            "10:00",
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock_value.date()), 0)
        self.assertEqual(self.store.recent_search_count(self.clock_value, 60), 0)
        self.assertEqual(self.line.push_requests, [])
        self.assertEqual(self.telegram.push_requests, [])

    async def test_AC_B2_line_telegram_and_multi_user_isolation(self) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-1")
        )
        await self.service.handle_inbound(
            self._line_event("/notify 07:30", user="123")
        )
        await self.service.handle_inbound(
            self._line_event("/notify 06:15", user="U-2")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 21:30", chat_id="123")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 06:00", chat_id="456")
        )

        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 15),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="07:30",
                start_date=date(2026, 12, 15),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-2"),
            UserNotifySettings(
                enabled=True,
                daily_time="06:15",
                start_date=date(2026, 12, 15),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:456"),
            UserNotifySettings(
                enabled=True,
                daily_time="06:00",
                start_date=date(2026, 12, 15),
            ),
        )

        await self.service.handle_inbound(
            self._line_event("/notify", user="123")
        )
        self.assertEqual(
            self._last_line_text(), "目前每日推播：開啟（每日 07:30）"
        )
        await self.service.handle_inbound(
            self._tg_event("/notify", chat_id="123")
        )
        self.assertEqual(
            self._last_telegram_text(), "目前每日推播：開啟（每日 21:30）"
        )
        await self.service.handle_inbound(
            self._tg_event("/notify off", chat_id="123")
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:123").daily_time, "07:30"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1").daily_time, "09:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-2").daily_time, "06:15"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:456").daily_time, "06:00"
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock_value.date()), 0)
        self.assertEqual(self.store.recent_search_count(self.clock_value, 60), 0)

    async def test_AC_B3_invalid_notify_inputs_preserve_setting_without_side_effects(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        invalid_values = (
            "9:00",
            "24:00",
            "23:60",
            "09:00:00",
            "0900",
            "09：00",
            "abc",
            "on",
            "OFF",
            "09:00 extra",
            "off extra",
        )
        for value in invalid_values:
            with self.subTest(value=value):
                await self.service.handle_inbound(
                    self._tg_event(f"/notify {value}")
                )
                self.assertEqual(
                    self._last_telegram_text(),
                    TELEGRAM_NOTIFY_USAGE_MESSAGE,
                )
                self.assertNotIn("已開啟", self._last_telegram_text())
                self.assertEqual(
                    self.store.get_notify_setting("telegram:123"),
                    UserNotifySettings(),
                )

        await self.service.handle_inbound(self._tg_event("/notify 09:00"))
        saved = UserNotifySettings(
            enabled=True,
            daily_time="09:00",
            start_date=date(2026, 12, 14),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"), saved
        )
        for value in invalid_values:
            with self.subTest(enabled_value=value):
                await self.service.handle_inbound(
                    self._tg_event(f"/notify {value}")
                )
                self.assertEqual(
                    self._last_telegram_text(),
                    TELEGRAM_NOTIFY_USAGE_MESSAGE,
                )
                self.assertNotIn("已開啟", self._last_telegram_text())
                self.assertEqual(
                    self.store.get_notify_setting("telegram:123"), saved
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock_value.date()), 0)
        self.assertEqual(self.store.recent_search_count(self.clock_value, 60), 0)
        self.assertEqual(self.telegram.push_requests, [])

    async def test_AC_B3_notify_does_not_enter_pending_and_slash_cancels_pending(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(self._last_telegram_text(), "目前每日推播：關閉")
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("09:00"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )

        await self.service.handle_inbound(self._tg_event("/notify 09:00"))
        self.assertEqual(
            self._last_telegram_text(), "已開啟每日推播：每日 09:00。"
        )

        await self.service.handle_inbound(self._tg_event("/airlines add"))
        self.assertEqual(
            self._last_telegram_text(), AIRLINES_ADD_PROMPT
        )
        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(
            self._last_telegram_text(), "目前每日推播：開啟（每日 09:00）"
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("9C"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._tg_event("/dates"))
        await self.service.handle_inbound(self._tg_event("2027-02-08"))
        self.assertIn(
            "出發日期：2027-02-08。", self._last_telegram_text()
        )
        await self.service.handle_inbound(self._tg_event("/notify off"))
        self.assertEqual(
            self._last_telegram_text(), "已關閉每日推播。"
        )
        reply_count = len(self.telegram.replies)
        await self.service.handle_inbound(self._tg_event("2027-02-21"))
        self.assertEqual(len(self.telegram.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(self.clock_value.date()), 0)

    async def test_AC_B6_reset_clears_notify_and_search_settings_only_for_user(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(
            self.store,
            "telegram:123",
            destination="KIX",
            airlines=("CI",),
        )
        self._save_search_settings(
            self.store, "line:U-1", destination="NRT"
        )
        self._save_search_settings(self.store, "telegram:456")
        await self.service.handle_inbound(self._tg_event("/notify 09:00"))
        await self.service.handle_inbound(
            self._line_event("/notify 21:30", user="U-1")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 09:00", chat_id="456")
        )

        await self.service.handle_inbound(self._tg_event("/reset"))
        reset_text = self._last_telegram_text()
        self.assertIn("已重設個人設定", reset_text)
        self.assertIn("目的地：FUK", reset_text)
        self.assertIn("出發日期：2026-12-15", reset_text)
        self.assertIn("回程日期：2026-12-22", reset_text)
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("開啟", reset_text)
        self.assertNotIn("天數", reset_text)
        self.assertNotIn("6 天", reset_text)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        await self.service.handle_inbound(self._tg_event("/notify"))
        self.assertEqual(self._last_telegram_text(), "目前每日推播：關閉")

        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination,
            "NRT",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1").daily_time, "21:30"
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:456").daily_time, "09:00"
        )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.telegram.push_requests],
            ["456"],
        )
        self.assertEqual(self.line.push_requests, [])
        self.assertEqual(len(self.provider.plans), 1)


class NotifyDailyPushTests(_NotifyTestBase):
    async def test_AC_B4_daily_push_times_channels_days_and_content(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        for key in ("line:U-a", "telegram:123", "line:U-c"):
            self._save_search_settings(self.store, key)
        self._save_search_settings(
            self.store, "telegram:123", destination="KIX"
        )
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 21:30", chat_id="123")
        )
        self.store.register_recipient("line", "U-c", self.clock_value)
        self._save_search_settings(self.store, "line:U-c")

        self.clock_value = datetime(2026, 12, 14, 8, 59, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.line.push_requests, [])
        self.assertEqual(self.telegram.push_requests, [])

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.provider.plans[0].destination, "FUK")
        self.assertEqual(self.provider.plans[0].date_start, date(2027, 2, 8))
        self.assertEqual(self.provider.plans[0].date_end, date(2027, 2, 13))
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(self.telegram.push_requests, [])
        self.assertIsInstance(self.line.push_requests[0][1][0], CarouselMessage)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-c", date(2026, 12, 14))
        )
        self.assertIsNone(
            self.store.get_daily_push_state(
                "telegram:123", date(2026, 12, 14)
            )
        )

        self.clock_value = datetime(2026, 12, 14, 9, 1, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.clock_value = datetime(2026, 12, 14, 12, 0, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 1)

        self.clock_value = datetime(2026, 12, 15, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(self.telegram.push_requests, [])
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )
        self.assertEqual(
            self.store.search_count(date(2026, 12, 15)), 1
        )

        self.clock_value = datetime(2026, 12, 15, 21, 30, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 3)
        self.assertEqual(self.provider.plans[-1].destination, "KIX")
        self.assertEqual(self.provider.plans[-1].date_start, date(2027, 2, 8))
        self.assertEqual(self.provider.plans[-1].date_end, date(2027, 2, 13))
        self.assertEqual(
            [recipient for recipient, _ in self.telegram.push_requests],
            ["123"],
        )
        self.assertEqual(
            self.store.get_daily_push_state(
                "telegram:123", date(2026, 12, 15)
            ),
            "notified",
        )
        self.assertEqual(len(self.line.push_requests), 2)
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-c", date(2026, 12, 15))
        )

    async def test_AC_B5_restart_after_missed_minute_no_catch_up(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 55, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )

        # Service was down at 09:00 and starts again at 09:05: no catch-up.
        self.clock_value = datetime(2026, 12, 14, 9, 5, tzinfo=tz)
        restarted_line = FakeLineClient()
        restarted = TravelBotService(
            self.service.settings,
            self.provider,
            TransportRouter({LINE_CHANNEL: restarted_line}),
            self.store,
            clock=lambda: self.clock_value,
        )
        self._services.append(restarted)
        result = await restarted.run_daily_search()
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(restarted_line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )

        self.clock_value = datetime(2026, 12, 15, 9, 0, tzinfo=tz)
        result = await restarted.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in restarted_line.push_requests],
            ["U-a"],
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B5_set_at_or_after_time_waits_until_next_day(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        for label, set_at in (
            ("09:05", datetime(2026, 12, 14, 9, 5, tzinfo=tz)),
            ("09:00", datetime(2026, 12, 14, 9, 0, tzinfo=tz)),
        ):
            with self.subTest(label=label):
                service, provider, line, _, store = self._new_environment()
                self.clock_value = set_at
                self._save_search_settings(store, "line:U-a")
                await service.handle_inbound(
                    self._line_event("/notify 09:00", user="U-a")
                )
                self.assertEqual(
                    line.replies[-1][1].text,
                    "已開啟每日推播：每日 09:00。",
                )
                self.assertEqual(
                    store.get_notify_setting("line:U-a").start_date,
                    date(2026, 12, 15),
                )
                result = await service.run_daily_search()
                self.assertEqual(result.status, "no_due_users")
                self.assertEqual(provider.plans, [])
                self.assertEqual(line.push_requests, [])

                self.clock_value = datetime(
                    2026, 12, 15, 9, 0, tzinfo=tz
                )
                result = await service.run_daily_search()
                self.assertEqual(result.status, "notified")
                self.assertEqual(
                    [recipient for recipient, _ in line.push_requests],
                    ["U-a"],
                )

    async def test_AC_B5_set_before_time_pushes_same_day(self) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 59, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.assertEqual(self.line.push_requests, [])
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )

    async def test_AC_B5_change_to_future_time_after_missed_pushes_same_day(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 59, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        # The service was not running at 09:00, so nothing was claimed.
        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/notify 10:00", user="U-a")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.assertEqual(self.line.push_requests, [])
        self.clock_value = datetime(2026, 12, 14, 10, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )

    async def test_AC_B5_changed_time_after_push_and_off_do_not_push_again(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        for user in ("U-a", "U-b"):
            self._save_search_settings(self.store, f"line:{user}")
            await self.service.handle_inbound(
                self._line_event("/notify 09:00", user=user)
            )
        self.clock_value = datetime(2026, 12, 14, 8, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/notify off", user="U-b")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-b"),
            UserNotifySettings(),
        )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(len(self.provider.plans), 1)

        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/notify 10:00", user="U-a")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )
        self.clock_value = datetime(2026, 12, 14, 10, 0, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 1)

        self.clock_value = datetime(2026, 12, 15, 10, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(len(self.provider.plans), 2)

    async def test_AC_B7_restart_preserves_setting_prevents_duplicate_and_keeps_before_time_push(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        db_path = Path(self.temp_dir.name) / "notify-restart.sqlite3"
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )

        self.clock_value = datetime(2026, 12, 14, 8, 50, tzinfo=tz)
        store = NotificationStore(db_path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                self.service.settings,
                provider,
                TransportRouter({LINE_CHANNEL: line}),
                store,
                clock=lambda: self.clock_value,
            )
            store.save_user_search_settings(
                "line:U-a",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                ),
                self.clock_value,
            )
            await service.handle_inbound(
                self._line_event("/notify 09:00", user="U-a")
            )
            self.assertEqual(
                line.replies[-1][1].text, "已開啟每日推播：每日 09:00。"
            )
            self.assertEqual(
                store.get_notify_setting("line:U-a").start_date,
                date(2026, 12, 14),
            )
        finally:
            store.close()

        self.clock_value = datetime(2026, 12, 14, 8, 55, tzinfo=tz)
        store = NotificationStore(db_path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                self.service.settings,
                provider,
                TransportRouter({LINE_CHANNEL: line}),
                store,
                clock=lambda: self.clock_value,
            )
            self.assertEqual(
                store.get_notify_setting("line:U-a").daily_time, "09:00"
            )
            self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
            result = await service.run_daily_search()
            self.assertEqual(result.status, "notified")
            self.assertEqual(
                [recipient for recipient, _ in line.push_requests], ["U-a"]
            )
            self.assertEqual(
                store.get_daily_push_state(
                    "line:U-a", date(2026, 12, 14)
                ),
                "notified",
            )
        finally:
            store.close()

        self.clock_value = datetime(2026, 12, 14, 9, 5, tzinfo=tz)
        store = NotificationStore(db_path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                self.service.settings,
                provider,
                TransportRouter({LINE_CHANNEL: line}),
                store,
                clock=lambda: self.clock_value,
            )
            self.assertEqual(
                store.get_notify_setting("line:U-a").daily_time, "09:00"
            )
            self.assertEqual(
                (await service.run_daily_search()).status, "no_due_users"
            )
            self.assertEqual(
                (
                    await service.run_daily_search(
                        datetime(2026, 12, 14, 9, 0, tzinfo=tz)
                    )
                ).status,
                "no_due_users",
            )
            self.assertEqual(line.push_requests, [])
            self.assertEqual(len(provider.plans), 1)
        finally:
            store.close()

        self.clock_value = datetime(2026, 12, 15, 9, 0, tzinfo=tz)
        store = NotificationStore(db_path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                self.service.settings,
                provider,
                TransportRouter({LINE_CHANNEL: line}),
                store,
                clock=lambda: self.clock_value,
            )
            result = await service.run_daily_search()
            self.assertEqual(result.status, "notified")
            self.assertEqual(
                [recipient for recipient, _ in line.push_requests], ["U-a"]
            )
            self.assertEqual(
                store.get_daily_push_state(
                    "line:U-a", date(2026, 12, 15)
                ),
                "notified",
            )
        finally:
            store.close()
        self.assertEqual(len(provider.plans), 2)

    async def test_AC_B7_v3_database_upgrade_preserves_data_and_defaults_off(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        db_path = Path(self.temp_dir.name) / "v3-upgrade.sqlite3"
        old = sqlite3.connect(db_path)
        try:
            old.executescript(
                """
                CREATE TABLE schedule_runs (
                    local_date TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE registered_recipients (
                    id INTEGER PRIMARY KEY,
                    channel TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    registered_at TEXT NOT NULL,
                    UNIQUE(channel, user_id)
                );
                CREATE TABLE user_search_settings (
                    user_id TEXT PRIMARY KEY,
                    destination TEXT,
                    trip_days INTEGER,
                    date_start TEXT,
                    date_end TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE source_budget_daily (
                    local_date TEXT PRIMARY KEY,
                    manual_queries INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE search_events (
                    id INTEGER PRIMARY KEY,
                    occurred_at_us INTEGER NOT NULL
                );
                """
            )
            old.execute(
                "INSERT INTO schedule_runs VALUES (?, ?, ?)",
                ("2026-12-13", "notified", "2026-12-13T09:00:00+08:00"),
            )
            old.execute(
                "INSERT INTO registered_recipients(channel, user_id, registered_at) "
                "VALUES (?, ?, ?)",
                ("line", "U-old", "2026-12-13T08:00:00+08:00"),
            )
            old.execute(
                "INSERT INTO registered_recipients(channel, user_id, registered_at) "
                "VALUES (?, ?, ?)",
                ("telegram", "123", "2026-12-13T08:01:00+08:00"),
            )
            old.execute(
                "INSERT INTO user_search_settings VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "line:U-old",
                    "KIX",
                    None,
                    "2027-02-08",
                    "2027-02-13",
                    "2026-12-13T08:00:00+08:00",
                ),
            )
            old.execute(
                "INSERT INTO source_budget_daily VALUES (?, ?, ?)",
                ("2026-12-14", 4, "2026-12-14T08:00:00+08:00"),
            )
            old.execute("PRAGMA user_version = 3")
            old.commit()
        finally:
            old.close()

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        store = NotificationStore(db_path)
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        try:
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-old"), ("telegram", "123")),
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-old"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                ),
            )
            self.assertEqual(store.search_count(date(2026, 12, 14)), 4)
            self.assertEqual(
                store.get_notify_setting("line:U-old"),
                UserNotifySettings(),
            )
            self.assertEqual(
                store.get_notify_setting("telegram:123"),
                UserNotifySettings(),
            )
            service = TravelBotService(
                self.service.settings,
                provider,
                TransportRouter(
                    {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
                ),
                store,
                clock=lambda: self.clock_value,
            )
            result = await service.run_daily_search()
            self.assertEqual(result.status, "no_due_users")
            self.assertEqual(provider.plans, [])
            self.assertEqual(line.push_requests, [])
            self.assertEqual(telegram.push_requests, [])
            self.assertEqual(store.search_count(date(2026, 12, 14)), 4)
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-old"), ("telegram", "123")),
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-old").destination,
                "KIX",
            )
        finally:
            store.close()

        reopened = sqlite3.connect(db_path)
        try:
            self.assertEqual(
                reopened.execute("PRAGMA user_version").fetchone()[0], 3
            )
            self.assertEqual(
                reopened.execute(
                    "SELECT status FROM schedule_runs WHERE local_date = ?",
                    ("2026-12-13",),
                ).fetchone()[0],
                "notified",
            )
            tables = {
                row[0]
                for row in reopened.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("user_notify_settings", tables)
            self.assertIn("user_daily_push_state", tables)
        finally:
            reopened.close()

    async def test_AC_B8_same_minute_same_criteria_shares_provider_and_later_uses_cache(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        for key, destination in (
            ("line:U-a", "FUK"),
            ("telegram:123", "FUK"),
            ("line:U-c", "FUK"),
            ("telegram:456", "KIX"),
        ):
            self._save_search_settings(
                self.store, key, destination=destination
            )
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 09:00", chat_id="123")
        )
        await self.service.handle_inbound(
            self._line_event("/notify 12:00", user="U-c")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 12:00", chat_id="456")
        )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.provider.plans[0].destination, "FUK")
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(
            [recipient for recipient, _ in self.telegram.push_requests],
            ["123"],
        )
        first_line_message = self.line.push_requests[0][1][0]
        self.assertIsInstance(first_line_message, CarouselMessage)

        self.clock_value = datetime(2026, 12, 14, 12, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.provider.plans[-1].destination, "KIX")
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 2)
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-c"],
        )
        self.assertEqual(
            [recipient for recipient, _ in self.telegram.push_requests],
            ["123", "456"],
        )
        self.assertEqual(
            self.line.push_requests[1][1][0].offers,  # type: ignore[union-attr]
            self.line.push_requests[0][1][0].offers,  # type: ignore[union-attr]
        )

    async def test_AC_B9_daily_push_not_blocked_by_short_rate_limit(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        service, provider, line, _, store = self._new_environment(
            rate_limit_max_queries=1, daily_search_limit=5
        )
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(store, "line:U-a")
        await service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        claim = store.claim_search(
            date(2026, 12, 14),
            datetime(2026, 12, 14, 8, 10, tzinfo=tz),
            daily_limit=5,
            max_queries=1,
            window_minutes=60,
        )
        self.assertEqual(claim, "claimed")
        self.assertEqual(store.search_count(date(2026, 12, 14)), 1)
        self.assertEqual(
            store.recent_search_count(
                datetime(2026, 12, 14, 9, 0, tzinfo=tz), 60
            ),
            1,
        )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(store.search_count(date(2026, 12, 14)), 2)
        self.assertEqual(
            store.recent_search_count(self.clock_value, 60), 2
        )

    async def test_AC_B9_quota_exhausted_isolates_groups_and_recovers_next_day(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        service, provider, line, _, store = self._new_environment(
            daily_search_limit=1
        )
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(
            store, "line:U-a", destination="FUK"
        )
        self._save_search_settings(
            store, "line:U-b", destination="KIX"
        )
        await service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        await service.handle_inbound(
            self._line_event("/notify 09:00", user="U-b")
        )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await service.run_daily_search()
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(
            [plan.destination for plan in provider.plans], ["FUK"]
        )
        self.assertEqual(store.search_count(date(2026, 12, 14)), 1)
        self.assertEqual(
            store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(
            store.get_daily_push_state("line:U-b", date(2026, 12, 14)),
            "quota_exhausted",
        )

        store.disable_notify("line:U-a", self.clock_value)
        self.clock_value = datetime(2026, 12, 15, 9, 0, tzinfo=tz)
        result = await service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )
        self.assertEqual(
            [plan.destination for plan in provider.plans], ["FUK", "KIX"]
        )
        self.assertEqual(store.search_count(date(2026, 12, 15)), 1)
        self.assertEqual(
            store.get_daily_push_state("line:U-b", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B9_provider_error_and_no_results_isolation(
        self,
    ) -> None:
        class OutcomeByDestinationProvider:
            configured = True

            def __init__(self) -> None:
                self.plans = []

            async def search(self, plan, *, now):
                self.plans.append(plan)
                if plan.destination == "KIX":
                    return (
                        make_date_result(
                            plan.date_start,
                            status="error",
                            error_message="upstream exploded",
                        ),
                    )
                if plan.destination == "NRT":
                    return (
                        make_date_result(
                            plan.date_start, status="no_results"
                        ),
                    )
                return (
                    make_date_result(
                        plan.date_start,
                        return_date=plan.date_end,
                        offers=(
                            make_offer(
                                departure_date=plan.date_start,
                                return_date=plan.date_end,
                            ),
                        ),
                    ),
                )

        provider = OutcomeByDestinationProvider()
        service, _, line, _, store = self._new_environment(
            provider=provider
        )
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        for user, destination in (
            ("U-a", "FUK"),
            ("U-b", "KIX"),
            ("U-c", "NRT"),
        ):
            self._save_search_settings(
                store, f"line:{user}", destination=destination
            )
            await service.handle_inbound(
                self._line_event("/notify 09:00", user=user)
            )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await service.run_daily_search()
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(
            store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(
            store.get_daily_push_state("line:U-b", date(2026, 12, 14)),
            "provider_error",
        )
        self.assertEqual(
            store.get_daily_push_state("line:U-c", date(2026, 12, 14)),
            "no_matches",
        )
        self.assertEqual(store.search_count(date(2026, 12, 14)), 3)

    async def test_AC_B9_single_user_push_failure_does_not_affect_others(
        self,
    ) -> None:
        line = FakeLineClient()
        line.fail_push_request_at = 1
        service, provider, line, _, store = self._new_environment(line=line)
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        for user in ("U-a", "U-b"):
            self._save_search_settings(store, f"line:{user}")
            await service.handle_inbound(
                self._line_event("/notify 09:00", user=user)
            )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await service.run_daily_search()
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )
        self.assertEqual(
            [recipient for recipient, _ in line.pushes], ["U-b"]
        )
        self.assertEqual(
            store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "delivery_error",
        )
        self.assertEqual(
            store.get_daily_push_state("line:U-b", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(store.search_count(date(2026, 12, 14)), 1)

    async def test_AC_B12_line_unfollow_stops_push_preserves_setting_and_refollow_resumes(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        for user in ("U-a", "U-b", "U-c"):
            self._save_search_settings(self.store, f"line:{user}")
            await self.service.handle_inbound(
                self._line_event("/notify 09:00", user=user)
            )

        self.clock_value = datetime(2026, 12, 14, 8, 30, tzinfo=tz)
        reply_count = len(self.line.replies)
        for user in ("U-a", "U-c"):
            await self.service.handle_inbound(
                self._line_event(kind="unfollow", user=user)
            )
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").daily_time, "09:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-c").daily_time, "09:00"
        )

        # Re-follow before 09:00 restores same-day delivery.
        self.clock_value = datetime(2026, 12, 14, 8, 40, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event(kind="welcome", user="U-c")
        )
        self.assertIn("歡迎", self.line.replies[-1][1].text)
        self.assertEqual(
            self.store.list_recipients(),
            (("line", "U-b"), ("line", "U-c")),
        )
        await self.service.handle_inbound(
            self._line_event("/notify", user="U-c")
        )
        self.assertEqual(
            self.line.replies[-1][1].text,
            "目前每日推播：開啟（每日 09:00）",
        )

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-b", "U-c"],
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-c", date(2026, 12, 14)),
            "notified",
        )

        # Re-follow after 09:00 does not catch up today; next day 09:00 pushes.
        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event(kind="welcome", user="U-a")
        )
        await self.service.handle_inbound(
            self._line_event("/notify", user="U-a")
        )
        self.assertEqual(
            self.line.replies[-1][1].text,
            "目前每日推播：開啟（每日 09:00）",
        )
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-b", "U-c"],
        )

        self.clock_value = datetime(2026, 12, 15, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-b", "U-c", "U-b", "U-c", "U-a"],
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )
        self.assertEqual(len(self.provider.plans), 2)

    async def test_AC_B13_reset_allows_same_day_repush_at_new_time_and_next_day(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)

        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/reset", user="U-a")
        )
        self.assertIn("每日推播：已關閉", self.line.replies[-1][1].text)
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        # Restore search criteria so the test focuses on notify repush state.
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 12:00", user="U-a")
        )
        self.assertEqual(
            self.line.replies[-1][1].text,
            "已開啟每日推播：每日 12:00。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )

        self.clock_value = datetime(2026, 12, 14, 12, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )

        self.clock_value = datetime(2026, 12, 15, 12, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-a", "U-a"],
        )
        self.assertEqual(len(self.provider.plans), 2)
        self.assertEqual(self.store.search_count(date(2026, 12, 15)), 1)

    async def test_AC_B13_reset_then_past_time_waits_until_next_day(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "notified"
        )
        self.assertEqual(len(self.line.push_requests), 1)

        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/reset", user="U-a")
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 08:00", user="U-a")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 15),
        )
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(self.line.push_requests), 1)

        self.clock_value = datetime(2026, 12, 15, 8, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(len(self.provider.plans), 2)

    async def test_AC_B13_without_reset_off_or_change_time_does_not_repush_same_day(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        self._save_search_settings(self.store, "telegram:123")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 09:00", chat_id="123")
        )
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(
            [recipient for recipient, _ in self.telegram.push_requests],
            ["123"],
        )
        self.assertEqual(len(self.provider.plans), 1)

        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        await self.service.handle_inbound(
            self._line_event("/notify off", user="U-a")
        )
        await self.service.handle_inbound(
            self._line_event("/notify 12:00", user="U-a")
        )
        await self.service.handle_inbound(
            self._tg_event("/notify 10:00", chat_id="123")
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 14),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123").start_date,
            date(2026, 12, 14),
        )

        self.clock_value = datetime(2026, 12, 14, 10, 0, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.telegram.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 1)

        self.clock_value = datetime(2026, 12, 14, 12, 0, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "no_due_users"
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.telegram.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 1)

        self.clock_value = datetime(2026, 12, 15, 10, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.telegram.push_requests],
            ["123", "123"],
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.provider.plans), 2)

        self.clock_value = datetime(2026, 12, 15, 12, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(len(self.telegram.push_requests), 2)
        self.assertEqual(len(self.provider.plans), 2)

    async def test_tick_due_notifications_claims_and_delivers_only_due_users(
        self,
    ) -> None:
        tz = ZoneInfo("Asia/Taipei")
        self.clock_value = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
        self._save_search_settings(self.store, "line:U-a")
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-a")
        )
        self.clock_value = datetime(2026, 12, 14, 8, 59, tzinfo=tz)
        result = await self.service.tick_due_notifications()
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(self.line.push_requests, [])

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        self.line.push_event.clear()
        result = await self.service.tick_due_notifications()
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.matches, 1)
        await asyncio.wait_for(self.line.push_event.wait(), timeout=1)
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(len(self.provider.plans), 1)
        result = await self.service.tick_due_notifications()
        self.assertEqual(result.status, "no_due_users")
        await self.service.close()
        self.assertEqual(len(self.line.push_requests), 1)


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
