from __future__ import annotations

import unittest
from datetime import date, time
from pathlib import Path

from tests.helpers import make_date_result, make_offer, make_settings
from travelbot.models import DateSearchResult
from travelbot.pricing import (
    build_offer_bubble,
    build_offer_carousel,
    build_search_plan,
    build_status_bubble,
    carousel_alt_text,
    format_offer_text,
    select_outcome,
)


class SearchPlanTests(unittest.TestCase):
    def test_builds_inclusive_departure_dates_and_skips_past(self) -> None:
        settings = make_settings(Path("/tmp"))
        plan = build_search_plan(settings, today=date(2027, 2, 10))
        self.assertEqual(plan.origin, "TPE")
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.trip_days, 6)
        self.assertEqual(plan.airlines, ("CI", "BR", "JL", "CX", "JX", "IT"))
        self.assertEqual(plan.departure_dates[0], date(2027, 2, 10))
        self.assertEqual(plan.departure_dates[-1], date(2027, 2, 22))
        self.assertEqual(len(plan.departure_dates), 13)
        self.assertEqual(plan.return_date(date(2027, 2, 8)), date(2027, 2, 13))

    def test_builds_all_dates_when_today_is_before_start(self) -> None:
        settings = make_settings(Path("/tmp"))
        plan = build_search_plan(settings, today=date(2026, 12, 14))
        self.assertEqual(len(plan.departure_dates), 15)
        self.assertEqual(plan.departure_dates[0], date(2027, 2, 8))
        self.assertEqual(plan.departure_dates[-1], date(2027, 2, 22))
        self.assertEqual(plan.return_date(date(2027, 2, 22)), date(2027, 2, 27))

    def test_all_dates_past_produces_empty_plan(self) -> None:
        settings = make_settings(Path("/tmp"))
        plan = build_search_plan(settings, today=date(2027, 2, 23))
        self.assertEqual(plan.departure_dates, ())

    def test_trip_days_override_changes_return_date(self) -> None:
        settings = make_settings(Path("/tmp"), trip_days=6)
        plan = build_search_plan(
            settings, today=date(2026, 12, 14), trip_days=8
        )
        self.assertEqual(plan.trip_days, 8)
        self.assertEqual(
            plan.return_date(date(2027, 2, 8)), date(2027, 2, 15)
        )
        default_plan = build_search_plan(settings, today=date(2026, 12, 14))
        self.assertEqual(default_plan.trip_days, 6)


class SelectOutcomeTests(unittest.TestCase):
    def test_picks_cheapest_per_date_then_top_eight_by_price(self) -> None:
        results = []
        for offset in range(10):
            departure = date(2027, 2, 8 + offset)
            cheap = make_offer(
                departure_date=departure,
                return_date=date(2027, 2, 13 + offset),
                total_price_twd=10000 + offset,
            )
            expensive = make_offer(
                departure_date=departure,
                return_date=date(2027, 2, 13 + offset),
                total_price_twd=20000 + offset,
            )
            results.append(
                make_date_result(
                    departure,
                    return_date=date(2027, 2, 13 + offset),
                    offers=(expensive, cheap),
                )
            )
        outcome = select_outcome(tuple(results), max_offers=8)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 8)
        self.assertEqual(
            [offer.total_price_twd for offer in outcome.offers],
            list(range(10000, 10008)),
        )
        self.assertEqual(outcome.failed_dates, ())

    def test_tie_break_uses_departure_time_then_airline(self) -> None:
        departure = date(2027, 2, 8)
        offers = (
            make_offer(
                departure_date=departure,
                airline="長榮航空",
                airline_code="BR",
                departure_time=time(9, 0),
                total_price_twd=15000,
            ),
            make_offer(
                departure_date=departure,
                airline="中華航空",
                airline_code="CI",
                departure_time=time(8, 0),
                total_price_twd=15000,
            ),
        )
        outcome = select_outcome(
            (make_date_result(departure, offers=offers),),
            max_offers=8,
        )
        self.assertEqual(outcome.offers[0].airline_code, "CI")
        self.assertEqual(outcome.offers[0].departure_time, time(8, 0))

    def test_fewer_than_eight_dates_are_all_shown(self) -> None:
        results = tuple(
            make_date_result(
                date(2027, 2, 8 + offset),
                offers=(make_offer(departure_date=date(2027, 2, 8 + offset)),),
            )
            for offset in range(3)
        )
        outcome = select_outcome(results, max_offers=8)
        self.assertEqual(len(outcome.offers), 3)

    def test_partial_error_keeps_successful_offers_and_failed_dates(self) -> None:
        results = (
            make_date_result(
                date(2027, 2, 8),
                offers=(make_offer(departure_date=date(2027, 2, 8)),),
            ),
            make_date_result(
                date(2027, 2, 9),
                status="error",
                error_message="blocked",
            ),
            make_date_result(date(2027, 2, 10), status="no_results"),
        )
        outcome = select_outcome(results, max_offers=8)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        self.assertEqual(outcome.failed_dates, (date(2027, 2, 9),))

    def test_all_no_results_is_no_results(self) -> None:
        results = (
            make_date_result(date(2027, 2, 8), status="no_results"),
            make_date_result(date(2027, 2, 9), status="no_results"),
        )
        outcome = select_outcome(results, max_offers=8)
        self.assertEqual(outcome.status, "no_results")
        self.assertEqual(outcome.offers, ())

    def test_partial_error_with_no_offers_is_error(self) -> None:
        results = (
            make_date_result(date(2027, 2, 8), status="error"),
            make_date_result(date(2027, 2, 9), status="no_results"),
        )
        outcome = select_outcome(results, max_offers=8)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.failed_dates, (date(2027, 2, 8),))

    def test_all_error_is_error(self) -> None:
        results = (
            make_date_result(date(2027, 2, 8), status="error"),
            make_date_result(date(2027, 2, 9), status="error"),
        )
        outcome = select_outcome(results, max_offers=8)
        self.assertEqual(outcome.status, "error")


class OfferFormattingTests(unittest.TestCase):
    def test_text_layout_shows_outbound_details_and_total_only(self) -> None:
        offer = make_offer()
        text = format_offer_text(offer)
        self.assertIn("TPE ⇄ FUK｜台灣虎航", text)
        self.assertIn("去程 2027-02-08｜08:30–12:00", text)
        self.assertIn("回程 2027-02-13", text)
        self.assertIn("來回總價 NT$16,780", text)
        self.assertIn("查詢：", text)
        self.assertIn("來源：Google Flights（fast-flights）", text)
        self.assertNotIn("去程 NT$", text)
        self.assertNotIn("回程 NT$", text)
        self.assertIn("回程航班明細以 Google Flights 為準", text)

    def test_flex_bubble_has_google_flights_button_and_no_split_amounts(self) -> None:
        offer = make_offer()
        bubble = build_offer_bubble(offer)
        footer = bubble["footer"]
        self.assertIsInstance(footer, dict)
        contents = footer["contents"]  # type: ignore[index]
        action = contents[0]["action"]  # type: ignore[index]
        self.assertEqual(action["label"], "查看 Google Flights")
        self.assertEqual(action["uri"], offer.booking_url)
        body = bubble["body"]
        self.assertNotIn("去程 NT$", str(body))
        self.assertNotIn("回程 NT$", str(body))

    def test_carousel_alt_text_uses_lowest_price(self) -> None:
        offers = (
            make_offer(total_price_twd=18000),
            make_offer(total_price_twd=16000),
        )
        text = carousel_alt_text(offers)
        self.assertEqual(text, "TPE ⇄ FUK 低價機票提醒：2 天，最低 NT$16,000")

    def test_status_bubble(self) -> None:
        bubble = build_status_bubble("⚠️ 部分日期查價失敗（2 天）")
        self.assertEqual(
            bubble["body"]["contents"][0]["text"],  # type: ignore[index]
            "⚠️ 部分日期查價失敗（2 天）",
        )

    def test_eight_offers_plus_status_fit_line_carousel(self) -> None:
        from travelbot.line import flex_payload_fits

        offers = tuple(
            make_offer(
                departure_date=date(2027, 2, 8 + offset),
                total_price_twd=16000 + offset,
            )
            for offset in range(8)
        )
        carousel = build_offer_carousel(
            tuple(build_offer_bubble(offer) for offer in offers)
            + (build_status_bubble("⚠️ 部分日期查價失敗（1 天）"),)
        )
        self.assertEqual(len(carousel["contents"]), 9)  # type: ignore[arg-type]
        self.assertTrue(flex_payload_fits(carousel))


if __name__ == "__main__":
    unittest.main()
