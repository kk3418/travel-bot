from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from tests.helpers import make_offer, make_priced, make_settings
from travelbot.config import Destination, ExchangeRate
from travelbot.constants import (
    LINE_MAX_FLEX_JSON_BYTES,
    LINE_MAX_TEXT_UNITS,
    utf16_code_units,
)
from travelbot.models import SearchRequest
from travelbot.pricing import (
    SEARCH_WINDOW_START_OFFSET_DAYS,
    _offer_detail_lines,
    build_offer_bubble,
    build_offer_carousel,
    build_search_requests,
    build_status_bubble,
    carousel_alt_text,
    convert_to_twd,
    filter_offers,
    format_offer_text,
)


class PricingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings(Path("."))
        self.request = SearchRequest(
            destination_id="tokyo",
            origins=("TPE", "TSA"),
            destinations=("NRT", "HND"),
            departure_start=date(2027, 1, 1),
            departure_end=date(2027, 3, 31),
            trip_days=5,
        )

    def filter(self, offers):
        return filter_offers(
            offers,
            self.request,
            self.settings,
            today=date(2026, 12, 9),
        )

    def test_any_total_price_is_accepted_budget_cap_is_removed(self) -> None:
        result = self.filter([make_offer(total_price=Decimal("50000"))])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].reference_total_twd, 50000)

    def test_rejects_invalid_route_duration_amount_and_naive_timestamp(self) -> None:
        offers = [
            make_offer(origin="KHH"),
            make_offer(destination="KIX"),
            make_offer(return_date=date(2027, 1, 16)),
            make_offer(outbound_amount=Decimal("0")),
            make_offer(inbound_amount=Decimal("-1")),
            make_offer(outbound_currency="TW"),
            make_offer(queried_at=datetime(2026, 12, 9)),
        ]
        self.assertEqual(self.filter(offers), ())

    def test_rejects_unofficial_booking_links(self) -> None:
        offers = [
            make_offer(booking_url="http://booking.tigerairtw.com/"),
            make_offer(booking_url="https://example.com/book"),
            make_offer(booking_url="https://booking.tigerairtw.com/?adult=2"),
        ]
        self.assertEqual(self.filter(offers), ())

    def test_currency_conversion_rounds_half_up_and_rejects_stale_rate(self) -> None:
        rates = {
            "JPY": ExchangeRate(Decimal("0.225"), date(2026, 12, 9)),
            "KRW": ExchangeRate(Decimal("0.02"), date(2026, 10, 1)),
        }
        self.assertEqual(
            convert_to_twd(Decimal("100"), "JPY", rates, date(2026, 12, 9)), 23
        )
        self.assertIsNone(
            convert_to_twd(Decimal("1000"), "KRW", rates, date(2026, 12, 9))
        )
        self.assertIsNone(
            convert_to_twd(Decimal("1000"), "USD", rates, date(2026, 12, 9))
        )

    def test_converts_each_direction_before_summing_reference_total(self) -> None:
        offer = make_offer(
            outbound_amount=Decimal("100"),
            inbound_amount=Decimal("100"),
            currency="JPY",
        )
        self.settings.exchange_rates_to_twd["JPY"] = ExchangeRate(
            Decimal("0.225"), date(2026, 12, 9)
        )
        result = self.filter([offer])
        self.assertEqual(result[0].outbound_twd, 23)
        self.assertEqual(result[0].inbound_twd, 23)
        self.assertEqual(result[0].reference_total_twd, 46)

    def test_missing_or_stale_currency_rate_rejects_whole_pair(self) -> None:
        offer = make_offer(
            outbound_amount=Decimal("1000"),
            inbound_amount=Decimal("1000"),
            currency="JPY",
        )
        self.settings.exchange_rates_to_twd["JPY"] = ExchangeRate(
            Decimal("0.22"), date(2026, 10, 1)
        )
        self.assertEqual(self.filter([offer]), ())

    def test_search_covers_every_destination_with_one_shared_date_range(self) -> None:
        settings = make_settings(Path("."), search_days=90)
        requests = build_search_requests(settings, today=date(2026, 12, 9))
        self.assertEqual(
            [request.destination_id for request in requests],
            ["tokyo", "osaka", "fukuoka", "okinawa"],
        )
        first = requests[0]
        self.assertEqual(first.departure_start, date(2027, 1, 8))
        self.assertEqual(first.departure_end, date(2027, 4, 7))
        self.assertEqual(
            (first.departure_end - first.departure_start).days + 1, 90
        )
        for request in requests:
            self.assertEqual(request.departure_start, first.departure_start)
            self.assertEqual(request.departure_end, first.departure_end)
            self.assertEqual(request.trip_days, settings.default_trip_days)
            self.assertEqual(request.origins, settings.origin_airports)

    def test_search_days_from_environment_change_the_shared_window(self) -> None:
        settings = make_settings(Path("."), search_days=60)
        requests = build_search_requests(settings, today=date(2026, 12, 9))
        first = requests[0]
        self.assertEqual(first.departure_start, date(2027, 1, 8))
        self.assertEqual(first.departure_end, date(2027, 3, 8))
        self.assertEqual(
            (first.departure_end - first.departure_start).days + 1, 60
        )

    def test_search_window_starts_one_month_out_not_tomorrow(self) -> None:
        settings = make_settings(Path("."))
        requests = build_search_requests(settings, today=date(2026, 12, 9))
        self.assertEqual(
            requests[0].departure_start,
            date(2026, 12, 9) + timedelta(days=SEARCH_WINDOW_START_OFFSET_DAYS),
        )

    def test_non_japan_destinations_are_searched_like_any_other(self) -> None:
        settings = make_settings(Path("."))
        settings.destinations["busan"] = Destination(
            id="busan", name="釜山", region="韓國", airports=("PUS",)
        )
        requests = build_search_requests(settings, today=date(2026, 12, 9))
        self.assertEqual(
            [request.destination_id for request in requests],
            ["tokyo", "osaka", "fukuoka", "okinawa", "busan"],
        )
        self.assertEqual(requests[4].destinations, ("PUS",))

    def test_notification_has_directional_prices_disclaimer_source_and_link(self) -> None:
        offer = make_offer(
            outbound_amount=Decimal("50000"),
            inbound_amount=Decimal("10000"),
            currency="JPY",
        )
        priced = make_priced(offer, outbound_twd=11000, inbound_twd=2200)
        text = format_offer_text(priced)
        self.assertIn("TPE ⇄ NRT", text)
        self.assertIn("去程 2027-01-10｜50,000.00 JPY（約 NT$11,000）", text)
        self.assertIn("回程 2027-01-15｜10,000.00 JPY（約 NT$2,200）", text)
        self.assertIn("每日價格參考合計 NT$13,200", text)
        self.assertIn("每日價格指標，未確認含稅與可售總價", text)
        self.assertNotIn("含稅總價 NT$", text)
        self.assertIn("來源：Test daily prices", text)
        self.assertIn("查詢：2026-12-09", text)
        self.assertIn("outbound=TPE-NRT", text)
        self.assertIn("inbound=NRT-TPE", text)
        self.assertIn("adult=1", text)
        self.assertIn("type=roundTrip", text)

    def test_formatted_offer_messages_fit_the_line_text_limit(self) -> None:
        start = date(2027, 1, 10)
        for index in range(7):
            priced = make_priced(
                make_offer(
                    total_price=Decimal(str(8000 + index)),
                    departure_date=start + timedelta(days=index),
                    return_date=start + timedelta(days=index + 5),
                )
            )
            text = format_offer_text(priced)
            self.assertIn("TPE ⇄ NRT", text)
            self.assertLessEqual(utf16_code_units(text), LINE_MAX_TEXT_UNITS)

    def test_overlong_booking_link_exceeds_the_line_text_limit(self) -> None:
        oversized = make_priced(
            make_offer(booking_url="https://booking.tigerairtw.com/" + ("x" * 6000))
        )
        self.assertGreater(utf16_code_units(format_offer_text(oversized)), LINE_MAX_TEXT_UNITS)

    def test_emoji_length_uses_utf16_code_units(self) -> None:
        self.assertEqual(utf16_code_units("🍎"), 2)


class OfferBubbleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offer = make_offer(
            outbound_amount=Decimal("4000"),
            inbound_amount=Decimal("6000"),
            airline="台灣虎航",
            source="Tigerair daily prices",
        )
        self.priced = make_priced(self.offer)

    def test_bubble_carries_every_text_layout_field(self) -> None:
        bubble = build_offer_bubble(self.priced)
        texts = " ".join(
            component["text"] for component in bubble["body"]["contents"]
        )
        self.assertIn("TPE ⇄ NRT｜台灣虎航", texts)
        self.assertIn("去程 2027-01-10", texts)
        self.assertIn("4,000.00 TWD", texts)
        self.assertIn("回程 2027-01-15", texts)
        self.assertIn("6,000.00 TWD", texts)
        self.assertIn("每日價格參考合計 NT$10,000", texts)
        self.assertIn("每日價格指標，未確認含稅與可售總價", texts)
        self.assertIn("來源：Tigerair daily prices", texts)
        self.assertIn("查詢：", texts)

    def test_bubble_booking_link_is_a_footer_uri_button(self) -> None:
        bubble = build_offer_bubble(self.priced)
        button = bubble["footer"]["contents"][0]
        self.assertEqual(button["action"]["type"], "uri")
        self.assertEqual(button["action"]["uri"], self.offer.booking_url)
        self.assertEqual(button["action"]["label"], "前往官網訂票")

    def test_bubble_fields_match_the_text_layout_line_by_line(self) -> None:
        bubble_texts = [
            component["text"] for component in build_offer_bubble(self.priced)["body"]["contents"]
        ]
        detail_lines = _offer_detail_lines(self.priced)
        self.assertEqual(tuple(bubble_texts), detail_lines)

    def test_status_bubble_is_a_plain_annotation_bubble(self) -> None:
        bubble = build_status_bubble("⚠️ 部分航線未能完成查價：TPE ⇄ HND。")
        self.assertEqual(bubble["type"], "bubble")
        self.assertEqual(
            bubble["body"]["contents"][0]["text"],
            "⚠️ 部分航線未能完成查價：TPE ⇄ HND。",
        )
        self.assertNotIn("header", bubble)
        self.assertNotIn("footer", bubble)

    def test_carousel_wraps_bubbles_in_a_carousel_container(self) -> None:
        carousel = build_offer_carousel(
            (
                build_offer_bubble(self.priced),
                build_status_bubble("⚠️ 部分航線未能完成查價：TPE ⇄ HND。"),
            )
        )
        self.assertEqual(carousel["type"], "carousel")
        self.assertEqual(len(carousel["contents"]), 2)
        self.assertEqual(carousel["contents"][0]["type"], "bubble")

    def test_alt_text_names_the_destination_count_and_lowest_price(self) -> None:
        other = make_priced(make_offer(destination="KIX", total_price=Decimal("12000")))
        alt = carousel_alt_text("東京", (self.priced, other))
        self.assertEqual(alt, "東京低價機票提醒：2 筆，最低 NT$10,000")

    def test_bubble_stays_small_enough_for_an_eight_page_carousel(self) -> None:
        start = date(2027, 1, 10)
        bubbles = tuple(
            build_offer_bubble(
                make_priced(
                    make_offer(
                        total_price=Decimal(str(8000 + index)),
                        departure_date=start + timedelta(days=index),
                        return_date=start + timedelta(days=index + 5),
                    )
                )
            )
            for index in range(9)
        )
        serialized = len(json.dumps(build_offer_carousel(bubbles), ensure_ascii=False))
        self.assertLess(serialized, LINE_MAX_FLEX_JSON_BYTES)


if __name__ == "__main__":
    unittest.main()
