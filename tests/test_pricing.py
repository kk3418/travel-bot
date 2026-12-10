from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from tests.helpers import make_offer, make_settings
from travelbot.config import ExchangeRate, Monitor
from travelbot.constants import LINE_MAX_TEXT_UNITS, utf16_code_units
from travelbot.models import PricedOffer, SearchRequest
from travelbot.pricing import (
    build_offer_batch,
    build_search_requests,
    convert_to_twd,
    filter_offers,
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

    def test_accepts_price_equal_to_budget(self) -> None:
        result = filter_offers(
            [make_offer(total_price=Decimal("12000"))],
            self.request,
            self.monitor,
            self.settings,
            today=date(2026, 12, 9),
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].total_price_twd, 12000)

    def test_rejects_invalid_route_stops_duration_passengers_and_tax(self) -> None:
        offers = [
            make_offer(origin="KHH"),
            make_offer(destination="KIX"),
            make_offer(direct=False),
            make_offer(return_date=date(2027, 1, 16)),
            make_offer(adults=2),
            make_offer(taxes_included=False),
        ]
        result = filter_offers(
            offers, self.request, self.monitor, self.settings, today=date(2026, 12, 9)
        )
        self.assertEqual(result, ())

    def test_rejects_over_budget_and_http_booking_link(self) -> None:
        offers = [
            make_offer(total_price=Decimal("12001")),
            make_offer(booking_url="http://airline.example/book"),
        ]
        result = filter_offers(
            offers, self.request, self.monitor, self.settings, today=date(2026, 12, 9)
        )
        self.assertEqual(result, ())

    def test_currency_conversion_rounds_half_up_and_rejects_stale_rate(self) -> None:
        rates = {
            "JPY": ExchangeRate(Decimal("0.225"), date(2026, 12, 9)),
            "KRW": ExchangeRate(Decimal("0.02"), date(2026, 10, 1)),
        }
        self.assertEqual(convert_to_twd(Decimal("100"), "JPY", rates, date(2026, 12, 9)), 23)
        self.assertIsNone(convert_to_twd(Decimal("1000"), "KRW", rates, date(2026, 12, 9)))
        self.assertIsNone(convert_to_twd(Decimal("1000"), "USD", rates, date(2026, 12, 9)))

    def test_converts_supported_foreign_offer_before_budget_check(self) -> None:
        offer = make_offer(total_price=Decimal("50000"), currency="JPY")
        result = filter_offers(
            [offer], self.request, self.monitor, self.settings, today=date(2026, 12, 9)
        )
        self.assertEqual(result[0].total_price_twd, 11000)

    def test_default_search_window_is_90_inclusive_days(self) -> None:
        requests = build_search_requests(
            self.settings, today=date(2026, 12, 9)
        )
        self.assertEqual(len(requests), 1)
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
        requests = build_search_requests(settings, trip_days_override=7, today=date(2026, 12, 9))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].trip_days, 7)

    def test_identity_includes_carrier_and_flight_numbers(self) -> None:
        offer = make_offer()
        self.assertNotEqual(
            offer_identity(offer),
            offer_identity(make_offer(airline="Other Air")),
        )
        self.assertNotEqual(
            offer_identity(offer),
            offer_identity(make_offer(flight_numbers=("EA999", "EA998"))),
        )

    def test_notification_format_includes_source_time_and_aggregator_label(self) -> None:
        offer = make_offer(
            total_price=Decimal("50000"),
            currency="JPY",
            link_provider="aggregator",
            booking_url="https://booking.example/itinerary",
        )
        batch = build_offer_batch((PricedOffer(offer, 11000),))
        self.assertEqual(len(batch.messages), 1)
        text = batch.messages[0].text
        self.assertIn("TPE ⇄ NRT", text)
        self.assertIn("含稅總價 NT$11,000", text)
        self.assertIn("50,000.00 JPY", text)
        self.assertIn("來源：Test provider", text)
        self.assertIn("查詢：2026-12-09", text)
        self.assertIn("訂票連結（彙整商）：https://booking.example/itinerary", text)

    def test_batch_has_one_complete_message_per_offer(self) -> None:
        offers = tuple(
            PricedOffer(
                make_offer(flight_numbers=(f"EA{index}", f"EA{index + 10}")),
                8000 + index,
            )
            for index in range(7)
        )
        batch = build_offer_batch(offers)
        self.assertEqual(len(batch.messages), 7)
        self.assertEqual(len(batch.oversized_offers), 0)
        for message in batch.messages:
            self.assertIn("TPE ⇄ NRT", message.text)
            self.assertLessEqual(utf16_code_units(message.text), LINE_MAX_TEXT_UNITS)

    def test_batch_skips_only_an_individually_overlong_offer(self) -> None:
        oversized = make_offer(
            flight_numbers=("EA600", "EA601"),
            booking_url="https://booking.example/" + ("x" * 6000),
            link_provider="aggregator",
        )
        normal = make_offer(
            flight_numbers=("EA700", "EA701"),
            booking_url="https://booking.example/short",
        )
        batch = build_offer_batch(
            (PricedOffer(oversized, 6000), PricedOffer(normal, 7000))
        )
        self.assertEqual(len(batch.messages), 1)
        self.assertEqual(batch.messages[0].offer.offer.flight_numbers, ("EA700", "EA701"))
        self.assertEqual(batch.oversized_offers, (PricedOffer(oversized, 6000),))

    def test_emoji_length_uses_utf16_code_units(self) -> None:
        self.assertEqual(utf16_code_units("🍎"), 2)


if __name__ == "__main__":
    unittest.main()
