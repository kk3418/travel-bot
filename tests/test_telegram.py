from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import httpx

from tests.helpers import (
    NOW,
    FakeFlightProvider,
    FakeLineClient,
    FakeTelegramClient,
    expected_line_quick_reply_items,
    clear_notify_and_today_push_state,
    make_date_result,
    make_offer,
    make_settings,
    register_recipients,
    remove_notify_setting,
    render_line_message,
    seed_notify_setting,
)
from travelbot.api import _line_event_to_inbound, create_app
from travelbot.bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.bot.commands import RESULT_USAGE_MESSAGE
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.texts import SUPPORTED_COUNTRIES_LINE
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
from travelbot.bot.texts import LINE_HELP_MESSAGE
from travelbot.models import (
    SearchOutcome,
    UserNotifySettings,
    UserSearchSettings,
)
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    TravelBotService,
    notify_start_date,
)
from travelbot.store import NotificationStore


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
    def test_channel_qualified_keys_do_not_collide(self) -> None:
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
            (25, [5, 5, 5, 5, 5]),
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

    def test_AC1_AC8_compose_caps_at_twenty_five_offers_and_five_messages(
        self,
    ) -> None:
        offers = make_offers(26)
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(len(messages), 5)
        self.assertEqual(
            [len(msg.offers) for msg in messages],  # type: ignore[union-attr]
            [5, 5, 5, 5, 5],
        )
        delivered = [
            offer for msg in messages for offer in msg.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(delivered, list(offers[:25]))
        payloads = message_payloads(messages)
        self.assertEqual(len(payloads), 5)
        for payload in payloads:
            self.assertLessEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)  # type: ignore[arg-type]
        rendered = "\n".join(str(payload["text"]) for payload in payloads)
        for dropped in offers[25:]:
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

    def test_AC6_telegram_transfer_tag_only_for_transfer_offers(self) -> None:
        direct = make_offer(stops=0)
        transfer = make_offer(stops=1, total_price_twd=15980)
        two_stops = make_offer(stops=2, total_price_twd=14980)
        three_stops = make_offer(stops=3, total_price_twd=13980)
        direct_text = offer_text(direct)
        transfer_text = offer_text(transfer)
        self.assertNotIn("轉機", direct_text)
        self.assertIn("轉機 1 次", transfer_text)
        self.assertIn("<code>轉機 1 次</code>", transfer_text)
        self.assertIn(
            "<code>轉機 2 次</code>", offer_text(two_stops)
        )
        self.assertIn(
            "<code>轉機 3 次</code>", offer_text(three_stops)
        )

        payload = message_payloads(
            compose_telegram(
                make_outcome((direct, transfer, two_stops))
            )
        )[0]
        self.assertEqual(payload["text"].count("轉機 1 次"), 1)
        self.assertEqual(payload["text"].count("轉機 2 次"), 1)
        self.assertNotIn("轉機 3 次", payload["text"])
        self.assertIn("<code>轉機 1 次</code>", payload["text"])
        self.assertIn("<code>轉機 2 次</code>", payload["text"])
        self.assertNotIn("reply_markup", payload)

    def test_AC5_telegram_codeshare_tag_and_compact_fallback(self) -> None:
        shared = make_offer(
            airline="全日空航空",
            airline_code="NH",
            airline_tag="承攬：長榮航空",
        )
        text = offer_text(shared)
        self.assertIn("<code>承攬：長榮航空</code>", text)
        self.assertIn("全日空航空", text)
        self.assertNotIn("（承攬：", text)

        escaped = offer_text(
            make_offer(airline_tag="承攬：A&B <Air>")
        )
        self.assertIn("<code>承攬：A&amp;B &lt;Air&gt;</code>", escaped)

        from travelbot.bot.compose import compact_offer_airline_tag
        from travelbot.bot.telegram import carousel_text

        base = make_offer(
            airline="",
            airline_code="NH",
            airline_tag="承攬：長榮航空",
        )
        compact_base = compact_offer_airline_tag(base)
        padding = TELEGRAM_MAX_TEXT_CHARS - len(offer_text(compact_base))
        self.assertGreater(padding, 0)
        offer = make_offer(
            airline="航" * padding,
            airline_code="NH",
            airline_tag="承攬：長榮航空",
        )
        self.assertGreater(len(offer_text(offer)), TELEGRAM_MAX_TEXT_CHARS)
        self.assertLessEqual(
            len(offer_text(compact_offer_airline_tag(offer))),
            TELEGRAM_MAX_TEXT_CHARS,
        )
        messages = compose_telegram(make_outcome((offer,)))
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        payload = message_payloads(messages)[0]
        self.assertLessEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)
        self.assertIn("<code>承攬</code>", payload["text"])
        self.assertNotIn("承攬：長榮航空", payload["text"])

        # Page-level overflow also compacts tags before dropping offers.
        page_padding = (
            TELEGRAM_MAX_TEXT_CHARS
            - len(
                carousel_text(
                    CarouselMessage(offers=(compact_base, compact_base))
                )
            )
        ) // 2
        self.assertGreater(page_padding, 0)
        page_offers = tuple(
            make_offer(
                airline="航" * page_padding,
                airline_tag="承攬：長榮航空",
                total_price_twd=15000 + index,
            )
            for index in range(2)
        )
        compact_page = tuple(
            compact_offer_airline_tag(offer) for offer in page_offers
        )
        self.assertLessEqual(
            len(
                carousel_text(
                    CarouselMessage(offers=compact_page)
                )
            ),
            TELEGRAM_MAX_TEXT_CHARS,
        )
        self.assertGreater(
            len(carousel_text(CarouselMessage(offers=page_offers))),
            TELEGRAM_MAX_TEXT_CHARS,
        )
        page_messages = compose_telegram(make_outcome(page_offers))
        self.assertEqual(len(page_messages), 1)
        self.assertEqual(len(page_messages[0].offers), 2)
        self.assertEqual(
            [offer.airline_tag for offer in page_messages[0].offers],
            ["承攬", "承攬"],
        )
        page_payload = message_payloads(page_messages)[0]
        self.assertLessEqual(
            len(page_payload["text"]), TELEGRAM_MAX_TEXT_CHARS
        )
        self.assertNotIn("承攬：長榮航空", page_payload["text"])

    def test_AC6_twenty_transfer_offers_fit_telegram_limits(self) -> None:
        offers = tuple(
            make_offer(total_price_twd=15000 + index, stops=1)
            for index in range(20)
        )
        messages = compose_telegram(make_outcome(offers))
        self.assertEqual(
            [len(message.offers) for message in messages], [5, 5, 5, 5]
        )
        for payload in message_payloads(messages):
            self.assertLessEqual(len(payload["text"]), TELEGRAM_MAX_TEXT_CHARS)
            self.assertEqual(payload["text"].count("轉機 1 次"), 5)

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
        line_object = render_line_message(message)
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

    def test_AC3_AC4_telegram_shows_return_times_when_present_and_keeps_date_only_otherwise(self) -> None:
        with_return = make_offer(
            return_departure_time=time(14, 0),
            return_arrival_time=time(16, 0),
            return_duration_minutes=120,
        )
        text = str(
            message_payloads(
                (compose_telegram(make_outcome((with_return,)))[0],)
            )[0]["text"]
        )
        self.assertIn("回程 2027-02-13｜14:00–16:00（2 小時）", text)
        self.assertNotIn("回程 2027-02-13</blockquote>", text)

        without_return = make_offer()
        fallback_text = str(
            message_payloads(
                (compose_telegram(make_outcome((without_return,)))[0],)
            )[0]["text"]
        )
        self.assertIn("回程 2027-02-13</blockquote>", fallback_text)
        self.assertNotIn("回程 2027-02-13｜", fallback_text)

        partial = make_offer(
            return_departure_time=time(14, 0),
            return_arrival_time=time(16, 0),
        )
        partial_text = str(
            message_payloads(
                (compose_telegram(make_outcome((partial,)))[0],)
            )[0]["text"]
        )
        self.assertIn("回程 2027-02-13</blockquote>", partial_text)
        self.assertNotIn("回程 2027-02-13｜", partial_text)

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

    def _telegram_event_for(
        self, chat_id: str, text: str = "", *, kind: str = "message"
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, chat_id),
            target=ReplyTarget(chat_id, channel=TELEGRAM_CHANNEL),
            kind=kind,
            text=text,
        )

    def _callback_event(self, chat_id: str = "456") -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, chat_id),
            target=ReplyTarget(chat_id, channel=TELEGRAM_CHANNEL),
            kind="callback",
            callback_query_id="cb-old",
        )

    def _line_event(self, text: str = "", *, kind: str = "message", user_id: str = "U-1") -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(LINE_CHANNEL, user_id),
            target=ReplyTarget("line-reply", channel=LINE_CHANNEL, user_id=user_id),
            kind=kind,
            text=text,
        )

    @staticmethod
    def _exchange(url: str) -> str:
        return url.split("#token=", 1)[1]

    def _telegram_settings_button(self, message: Message) -> tuple[str, str]:
        self.assertIsInstance(message, StatusMessage)
        assert isinstance(message, StatusMessage)
        markup = message.reply_markup
        self.assertIsNotNone(markup)
        assert markup is not None
        rows = markup["inline_keyboard"]  # type: ignore[index]
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 1)
        button = rows[0][0]
        self.assertEqual(button["text"], "開啟設定")
        self.assertTrue(
            button["url"].startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        for removed in (
            "/destination",
            "/dates",
            "/airlines",
            "/notify",
            "/reset",
            "/query",
            "/help",
        ):
            self.assertNotIn(removed, message.text)
        return button["url"], self._exchange(button["url"])

    async def test_AC3_telegram_start_includes_supported_countries(self) -> None:
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        welcome_message = self.telegram.replies[-1][1]
        assert isinstance(welcome_message, StatusMessage)
        self.assertIn(SUPPORTED_COUNTRIES_LINE, welcome_message.text)
        self.assertIn(
            "支援的國家／地區：日本、韓國、香港、澳門、中國、泰國、越南、"
            "新加坡、義大利、德國、法國、奧地利、捷克、英國、澳洲、美國",
            welcome_message.text,
        )
        self.assertNotIn("台灣", SUPPORTED_COUNTRIES_LINE)
        self.assertIn("歡迎使用機票提醒 bot！", welcome_message.text)
        self.assertIn("目前航線：TPE ⇄ FUK", welcome_message.text)
        self.assertIn("可用方式：", welcome_message.text)
        self.assertIn("/result", welcome_message.text)
        self.assertNotIn("/help", welcome_message.text)

    async def test_AC4_telegram_start_has_inline_settings_button(self) -> None:
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        self.assertEqual(len(self.telegram.replies), 1)
        welcome_message = self.telegram.replies[-1][1]
        welcome_url, welcome_short = self._telegram_settings_button(
            welcome_message
        )
        assert isinstance(welcome_message, StatusMessage)
        self.assertIn("/result", welcome_message.text)
        self.assertNotIn("/help", welcome_message.text)
        self.assertIn("目前航線：TPE ⇄ FUK", welcome_message.text)
        self.assertIn("歡迎", welcome_message.text)
        welcome_exchanged = self.service.web_auth.exchange_short_token(
            welcome_short, now=NOW
        )
        self.assertIsNotNone(welcome_exchanged)
        welcome_long, expires_at = welcome_exchanged  # type: ignore[misc]
        self.assertEqual(expires_at, NOW + timedelta(days=7))
        self.assertEqual(
            self.service.web_auth.authenticate_long_token(
                welcome_long, now=NOW
            ),
            "telegram:123",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(self.store.list_recipients(), (("telegram", "123"),))
        self.assertEqual(self.provider.plans, [])

    async def test_AC4_telegram_start_shows_current_saved_destination(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(destination="KIX"),
            NOW,
        )
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        welcome_message = self.telegram.replies[-1][1]
        assert isinstance(welcome_message, StatusMessage)
        self.assertIn("目前航線：TPE ⇄ KIX", welcome_message.text)
        self.assertNotIn("TPE ⇄ FUK", welcome_message.text)
        self.assertNotIn("/help", welcome_message.text)
        self.assertIn("/result", welcome_message.text)
        self._telegram_settings_button(welcome_message)
        self.assertEqual(self.provider.plans, [])

    async def test_AC4_telegram_start_updates_after_settings_change(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(destination="KIX"),
            NOW,
        )
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        first = self.telegram.replies[-1][1]
        assert isinstance(first, StatusMessage)
        self.assertIn("目前航線：TPE ⇄ KIX", first.text)

        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(destination="NRT"),
            NOW,
        )
        await self.service.handle_inbound(self._telegram_event(kind="welcome"))
        second = self.telegram.replies[-1][1]
        assert isinstance(second, StatusMessage)
        self.assertIn("目前航線：TPE ⇄ NRT", second.text)
        self.assertNotIn("TPE ⇄ KIX", second.text)

    async def test_AC11_telegram_settings_url_and_short_token_binding(self) -> None:
        url = self.service.telegram_settings_url("777")
        short = self._exchange(url)
        exchanged = self.service.web_auth.exchange_short_token(short, now=NOW)
        self.assertIsNotNone(exchanged)
        long_token, expires_at = exchanged  # type: ignore[misc]
        self.assertEqual(expires_at, NOW + timedelta(days=7))
        self.assertEqual(
            self.service.web_auth.authenticate_long_token(long_token, now=NOW),
            "telegram:777",
        )
        self.assertIsNone(
            self.service.web_auth.authenticate_long_token(
                long_token, now=expires_at
            )
        )

    async def test_AC1_telegram_result_extra_returns_usage_error(self) -> None:
        await self.service.handle_inbound(
            self._telegram_event("/result extra")
        )
        self.assertEqual(len(self.telegram.replies), 1)
        reply = self.telegram.replies[-1][1]
        self.assertIsInstance(reply, StatusMessage)
        assert isinstance(reply, StatusMessage)
        self.assertEqual(reply.text, RESULT_USAGE_MESSAGE)
        self.assertIsNone(reply.reply_markup)
        self.assertIsNone(reply.line_help_uri)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)
        self.assertEqual(self.store.list_recipients(), (("telegram", "123"),))

    async def test_AC12_removed_telegram_commands_are_silent_and_do_not_register(
        self,
    ) -> None:
        removed_texts = (
            "/query",
            "/query 8",
            "/query@mybot",
            "/help",
            "/help extra",
            "/help@mybot",
            "/destination",
            "/destination kix",
            "/destination@mybot kix",
            "/dates",
            "/dates 2027-02-08 2027-02-15",
            "/dates@mybot 2027-02-08 2027-02-15",
            "/airlines",
            "/airlines toggle ci",
            "/airlines add",
            "/airlines reset",
            "/airlines@mybot toggle ci",
            "/notify",
            "/notify 09:00",
            "/notify off",
            "/notify@mybot 09:00",
            "/reset",
            "/reset 8",
            "/reset@mybot",
            "2027-02-08",
            "2027-02-15",
        )
        for text in removed_texts:
            with self.subTest(text=text):
                await self.service.handle_inbound(
                    self._telegram_event_for("456", text)
                )
        self.assertEqual(self.telegram.replies, [])
        self.assertEqual(self.telegram.pushes, [])
        self.assertEqual(self.store.list_recipients(), ())
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )
        self.assertFalse(
            self.store.get_notify_setting("telegram:456").enabled
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC12_old_telegram_callbacks_answer_only_and_never_register(
        self,
    ) -> None:
        await self.service.handle_inbound(self._callback_event("456"))
        self.assertEqual(self.telegram.callback_answers, ["cb-old"])
        self.assertEqual(self.telegram.replies, [])
        self.assertEqual(self.telegram.pushes, [])
        self.assertEqual(self.store.list_recipients(), ())
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )

        # A failed callback answer logs a warning and still never mutates state.
        self.telegram.fail_callback_answer_at = 2
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            await self.service.handle_inbound(self._callback_event("456"))
        self.assertTrue(
            any("Telegram callback answer failed." in line for line in logs.output)
        )
        self.assertEqual(self.store.list_recipients(), ())
        self.assertEqual(self.telegram.replies, [])

        # A normal message still registers and no pending setting exists.
        await self.service.handle_inbound(
            self._telegram_event_for("456", "hello")
        )
        self.assertEqual(self.store.list_recipients(), (("telegram", "456"),))
        await self.service.handle_inbound(
            self._telegram_event_for("456", "2027-02-08")
        )
        self.assertEqual(self.telegram.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("telegram:456"),
            UserSearchSettings(),
        )

    async def test_AC13_line_help_returns_settings_link_and_old_commands_are_ignored(
        self,
    ) -> None:
        await self.service.handle_inbound(
            self._line_event("/destination kix", user_id="U-old")
        )
        await self.service.handle_inbound(
            self._line_event("/reset", user_id="U-old")
        )
        self.assertEqual(self.line.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-old"),
            UserSearchSettings(),
        )
        self.assertEqual(self.store.list_recipients(), ())

        await self.service.handle_inbound(self._line_event("/query"))
        await self.service.handle_inbound(self._line_event("/query 8"))
        self.assertEqual(self.line.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-old"),
            UserSearchSettings(),
        )
        self.assertEqual(self.store.list_recipients(), ())

        await self.service.handle_inbound(self._line_event("/help"))
        self.assertEqual(len(self.line.replies), 1)
        reply = self.line.replies[-1][1]
        self.assertIsInstance(reply, StatusMessage)
        assert isinstance(reply, StatusMessage)
        self.assertEqual(reply.text, LINE_HELP_MESSAGE)
        self.assertTrue(
            reply.line_help_uri.startswith(
                "https://line-settings.example.test/line/settings#token="
            )
        )
        payload = render_line_message(reply)
        self.assertEqual(payload["type"], "flex")
        self.assertEqual(
            payload["contents"]["body"]["contents"][1]["action"]["type"],
            "uri",
        )
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_quick_reply_items(
                payload["quickReply"]["items"][1]["action"]["uri"]
            ),
        )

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

    async def test_AC1_telegram_result_command_acknowledges_and_pushes_result(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
            ),
            NOW,
        )
        await self.service.handle_inbound(self._telegram_event("/result"))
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
        seed_notify_setting(
            self.store,
            "telegram:123",
            "09:00",
            NOW.date(),
            NOW,
            result_limit=25,
        )
        await self.service.handle_inbound(self._telegram_event("/result"))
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

    async def test_AC2_telegram_result_applies_personal_result_limit(self) -> None:
        offers = make_offers(12)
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
        seed_notify_setting(
            self.store,
            "telegram:123",
            "09:00",
            NOW.date(),
            NOW,
            result_limit=5,
        )
        await self.service.handle_inbound(self._telegram_event("/result"))
        self.assertEqual(len(self.telegram.push_requests), 1)
        messages = self.telegram.push_requests[0][1]
        self.assertEqual(len(messages), 1)
        delivered = [
            offer for message in messages for offer in message.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(
            [offer.total_price_twd for offer in delivered],
            list(range(10000, 10005)),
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
        await self.service.handle_inbound(self._telegram_event("/result"))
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
        await self.service.handle_inbound(self._telegram_event("/result"))
        self.assertEqual(
            self.telegram.replies[-1][1].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.telegram.push_requests), 1)
        messages = self.telegram.push_requests[0][1]
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertEqual(messages[0].text, NO_PUSH_CONTENT_MESSAGE)  # type: ignore[union-attr]
        self.assertNotIn("⚠️", messages[0].text)  # type: ignore[union-attr]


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
        event = normalize_update(self._update(text="/result"), self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "message")
        self.assertEqual(event.text, "/result")

    def test_AC4_start_with_bot_suffix_normalizes_to_welcome(self) -> None:
        event = normalize_update(self._update(text="/start@mybot"), self.settings)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "welcome")

    def test_non_text_message_is_ignored(self) -> None:
        update = {
            "update_id": 1,
            "message": {"chat": {"id": 123, "type": "private"}, "photo": []},
        }
        self.assertIsNone(normalize_update(update, self.settings))

    def test_AC1_any_private_chat_is_accepted(self) -> None:
        event = normalize_update(
            self._update(text="/result", chat_id=999), self.settings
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
                    "message": {"chat": chat, "text": "/result"},
                }
                self.assertIsNone(normalize_update(update, self.settings))

    def test_AC2_missing_or_blank_chat_id_is_ignored(self) -> None:
        for chat in ({"type": "private"}, {"id": "", "type": "private"}):
            with self.subTest(chat=chat):
                update = {
                    "update_id": 1,
                    "message": {"chat": chat, "text": "/result"},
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
        event = normalize_update(self._update(text="/result", chat_id=123), self.settings)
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

    async def test_AC3_set_my_commands_registers_start_and_result_only(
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
            {"command": "result", "description": "立即查詢"},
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
        self.assertEqual(command_names, ["start", "result"])
        for removed in (
            "help",
            "query",
            "dates",
            "destination",
            "airlines",
            "notify",
            "reset",
        ):
            self.assertNotIn(removed, command_names)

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

    async def test_AC12_answer_callback_only_payload(self) -> None:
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
            self.assertFalse(
                hasattr(client, "edit_message_reply_markup")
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
                        "message": {"chat": {"id": 123, "type": "private"}, "text": "/result"},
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
            self.assertEqual([event.text for event in service.events], ["/result"])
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
                            "text": "/result",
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
            seed_notify_setting(store, key, "09:00", NOW.date(), NOW)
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

            line_payload = render_line_message(line.push_requests[0][1][0])
            self.assertEqual(line_payload["type"], "flex")
            self.assertEqual(line_payload["contents"]["type"], "carousel")
            self.assertEqual(
                line_payload["quickReply"]["items"],
                expected_line_quick_reply_items(
                    line_payload["quickReply"]["items"][1]["action"]["uri"]
                ),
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
                seed_notify_setting(store, key, "09:00", NOW.date(), NOW)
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
            seed_notify_setting(store, key, "09:00", NOW.date(), NOW)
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
        seed_notify_setting(
            store,
            "telegram:123",
            "09:00",
            NOW.date(),
            NOW,
            result_limit=20,
        )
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
            seed_notify_setting(store, key, "09:00", NOW.date(), NOW)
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

    def _enable_line_notify(
        self,
        store: NotificationStore,
        user: str,
        time_value: str,
    ) -> None:
        current = self.clock_value
        store.register_recipient("line", user, current)
        seed_notify_setting(
            store,
            f"line:{user}",
            time_value,
            notify_start_date(time_value, current),
            current,
        )

    def _enable_telegram_notify(
        self,
        store: NotificationStore,
        chat_id: str,
        time_value: str,
    ) -> None:
        current = self.clock_value
        store.register_recipient("telegram", chat_id, current)
        seed_notify_setting(
            store,
            f"telegram:{chat_id}",
            time_value,
            notify_start_date(time_value, current),
            current,
        )

    def _disable_line_notify(
        self, store: NotificationStore, user: str
    ) -> None:
        remove_notify_setting(store, f"line:{user}")

    def _reset_line_settings(
        self, store: NotificationStore, user: str
    ) -> None:
        key = f"line:{user}"
        current = self.clock_value
        store.save_user_search_settings(key, UserSearchSettings(), current)
        clear_notify_and_today_push_state(store, key, current.date())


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
        self._enable_line_notify(self.store, "U-a", "09:00")
        self._enable_telegram_notify(self.store, "123", "21:30")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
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
                self._enable_line_notify(store, "U-a", "09:00")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
        # The service was not running at 09:00, so nothing was claimed.
        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        self._enable_line_notify(self.store, "U-a", "10:00")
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
            self._enable_line_notify(self.store, user, "09:00")
        self.clock_value = datetime(2026, 12, 14, 8, 30, tzinfo=tz)
        self._disable_line_notify(self.store, "U-b")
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
        self._enable_line_notify(self.store, "U-a", "10:00")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
        self._enable_telegram_notify(self.store, "123", "09:00")
        self._enable_line_notify(self.store, "U-c", "12:00")
        self._enable_telegram_notify(self.store, "456", "12:00")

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
        self._enable_line_notify(store, "U-a", "09:00")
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
        self._enable_line_notify(store, "U-a", "09:00")
        self._enable_line_notify(store, "U-b", "09:00")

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

        remove_notify_setting(store, "line:U-a")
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
                self.max_stops_calls = []

            async def search(self, criteria, *, now, max_stops: int | None = None):
                self.plans.append(criteria)
                self.max_stops_calls.append(max_stops)
                if criteria.destination == "KIX":
                    return (
                        make_date_result(
                            criteria.date_start,
                            status="error",
                            error_message="upstream exploded",
                        ),
                    )
                if criteria.destination == "NRT":
                    return (
                        make_date_result(
                            criteria.date_start, status="no_results"
                        ),
                    )
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        offers=(
                            make_offer(
                                departure_date=criteria.date_start,
                                return_date=criteria.date_end,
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
            self._enable_line_notify(store, user, "09:00")

        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await service.run_daily_search()
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(
            [(plan.destination, max_stops) for plan, max_stops in zip(
                provider.plans, provider.max_stops_calls
            )],
            [("FUK", None), ("KIX", None), ("NRT", None)],
        )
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
            self._enable_line_notify(store, user, "09:00")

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
            self._enable_line_notify(self.store, user, "09:00")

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
        self.assertTrue(self.store.get_notify_setting("line:U-c").enabled)
        self.assertEqual(
            self.store.get_notify_setting("line:U-c").daily_time, "09:00"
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
        self._enable_line_notify(self.store, "U-a", "09:00")
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        result = await self.service.run_daily_search()
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-a"]
        )
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)

        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        self._reset_line_settings(self.store, "U-a")
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        # Restore search criteria so the test focuses on notify repush state.
        self._save_search_settings(self.store, "line:U-a")
        self._enable_line_notify(self.store, "U-a", "12:00")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
        self.clock_value = datetime(2026, 12, 14, 9, 0, tzinfo=tz)
        self.assertEqual(
            (await self.service.run_daily_search()).status, "notified"
        )
        self.assertEqual(len(self.line.push_requests), 1)

        self.clock_value = datetime(2026, 12, 14, 9, 30, tzinfo=tz)
        self._reset_line_settings(self.store, "U-a")
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self._save_search_settings(self.store, "line:U-a")
        self._enable_line_notify(self.store, "U-a", "08:00")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
        self._enable_telegram_notify(self.store, "123", "09:00")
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
        self._disable_line_notify(self.store, "U-a")
        self._enable_line_notify(self.store, "U-a", "12:00")
        self._enable_telegram_notify(self.store, "123", "10:00")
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
        self._enable_line_notify(self.store, "U-a", "09:00")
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
            [[{"update_id": 5, "message": {"chat": {"id": 123, "type": "private"}, "text": "/result"}}]]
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
