from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from tests.helpers import make_offer, make_priced, make_settings
from travelbot.config import Destination, ExchangeRate, Monitor
from travelbot.constants import (
    LINE_MAX_FLEX_JSON_BYTES,
    LINE_MAX_TEXT_UNITS,
    utf16_code_units,
)
from travelbot.models import SearchRequest
from travelbot.pricing import (
    _offer_detail_lines,
    build_offer_bubble,
    build_offer_carousel,
    build_search_requests,
    build_status_bubble,
    carousel_alt_text,
    convert_to_twd,
    effective_monitors,
    filter_offers,
    format_offer_text,
    offer_identity,
)


class PricingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings(Path("."))
        self.monitor = self.settings.monitors[0]
        self.request = SearchRequest(
            monitor_id=self.monitor.id,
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

    def test_default_search_window_is_90_inclusive_days(self) -> None:
        requests = build_search_requests(self.settings, today=date(2026, 12, 9))
        self.assertEqual(
            [request.destination_id for request in requests],
            ["tokyo", "osaka", "fukuoka", "okinawa"],
        )
        self.assertEqual(requests[0].departure_start, date(2026, 12, 10))
        self.assertEqual(requests[0].departure_end, date(2027, 3, 9))
        self.assertEqual(
            (requests[0].departure_end - requests[0].departure_start).days + 1,
            90,
        )

    def test_disabled_monitors_are_not_searched_and_days_override(self) -> None:
        disabled = Monitor(
            id="disabled",
            enabled=False,
            destination="tokyo",
            max_price_twd=10000,
            trip_days=3,
            date_start=None,
            date_end=None,
        )
        settings = make_settings(Path("."), monitors=(self.monitor, disabled))
        requests = build_search_requests(
            settings, trip_days_override=7, today=date(2026, 12, 9)
        )
        self.assertEqual(
            [request.monitor_id for request in requests],
            ["tokyo-5-days", "auto-osaka", "auto-fukuoka", "auto-okinawa"],
        )
        self.assertEqual(requests[0].trip_days, 7)

    def test_disabled_monitor_destination_falls_back_to_defaults(self) -> None:
        disabled = Monitor(
            id="disabled",
            enabled=False,
            destination="tokyo",
            max_price_twd=10000,
            trip_days=3,
            date_start=None,
            date_end=None,
        )
        settings = make_settings(Path("."), monitors=(disabled,))
        requests = build_search_requests(settings, today=date(2026, 12, 9))
        self.assertEqual(requests[0].monitor_id, "auto-tokyo")
        self.assertEqual(requests[0].trip_days, 5)
        self.assertEqual(requests[0].departure_start, date(2026, 12, 10))

    def test_effective_monitors_keep_enabled_monitor_dates_and_defaults_elsewhere(
        self,
    ) -> None:
        dated = Monitor(
            id="osaka-window",
            enabled=True,
            destination="osaka",
            max_price_twd=9000,
            trip_days=4,
            date_start=date(2027, 3, 1),
            date_end=date(2027, 3, 31),
        )
        settings = make_settings(Path("."), monitors=(dated,))
        effective = effective_monitors(settings)
        self.assertEqual(
            [(monitor.id, monitor.trip_days) for monitor in effective],
            [
                ("auto-tokyo", 5),
                ("osaka-window", 4),
                ("auto-fukuoka", 5),
                ("auto-okinawa", 5),
            ],
        )
        self.assertIsNone(effective[0].date_start)
        self.assertEqual(
            (effective[1].date_start, effective[1].date_end),
            (date(2027, 3, 1), date(2027, 3, 31)),
        )

    def test_effective_monitors_exclude_non_japan_destinations(self) -> None:
        settings = make_settings(Path("."))
        settings.destinations["busan"] = Destination(
            id="busan", name="釜山", region="韓國", airports=("PUS",)
        )
        effective = effective_monitors(settings)
        self.assertEqual(
            [monitor.destination for monitor in effective],
            ["tokyo", "osaka", "fukuoka", "okinawa"],
        )

    def test_all_enabled_monitors_of_a_destination_are_searched(self) -> None:
        short = Monitor(
            id="tokyo-short",
            enabled=True,
            destination="tokyo",
            max_price_twd=12000,
            trip_days=3,
            date_start=date(2027, 1, 10),
            date_end=date(2027, 1, 12),
        )
        long = Monitor(
            id="tokyo-long",
            enabled=True,
            destination="tokyo",
            max_price_twd=15000,
            trip_days=7,
            date_start=date(2027, 2, 1),
            date_end=date(2027, 2, 2),
        )
        settings = make_settings(Path("."), monitors=(short, long))
        effective = effective_monitors(settings)
        self.assertEqual(
            [monitor.id for monitor in effective],
            ["tokyo-short", "tokyo-long", "auto-osaka", "auto-fukuoka", "auto-okinawa"],
        )
        requests = build_search_requests(settings, today=date(2026, 12, 9))
        self.assertEqual(
            [request.monitor_id for request in requests[:2]],
            ["tokyo-short", "tokyo-long"],
        )
        self.assertEqual(requests[0].trip_days, 3)
        self.assertEqual(
            (requests[0].departure_start, requests[0].departure_end),
            (date(2027, 1, 10), date(2027, 1, 12)),
        )
        self.assertEqual(requests[1].trip_days, 7)
        self.assertEqual(
            (requests[1].departure_start, requests[1].departure_end),
            (date(2027, 2, 1), date(2027, 2, 2)),
        )

    def test_identity_uses_route_dates_and_airline_not_price(self) -> None:
        offer = make_offer()
        self.assertEqual(offer_identity(offer), offer_identity(make_offer(total_price=Decimal("1"))))
        self.assertNotEqual(
            offer_identity(offer), offer_identity(make_offer(airline="Other Air"))
        )
        self.assertNotEqual(
            offer_identity(offer),
            offer_identity(make_offer(departure_date=date(2027, 1, 11))),
        )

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

    def test_alt_text_names_the_region_count_and_lowest_price(self) -> None:
        other = make_priced(make_offer(destination="KIX", total_price=Decimal("12000")))
        alt = carousel_alt_text("日本", (self.priced, other))
        self.assertEqual(alt, "日本低價機票提醒：2 筆，最低 NT$10,000")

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
