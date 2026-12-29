from __future__ import annotations

import json
import unittest
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from tests.helpers import (
    make_criteria,
    make_date_result,
    make_offer,
)
from travelbot.bot.compose import format_return_line
from travelbot.bot.line import (
    _offer_detail_lines,
    build_offer_bubble,
    build_offer_carousel,
    carousel_alt_text,
    flex_payload_fits,
)
from travelbot.bot.telegram import compose_telegram
from travelbot.bot.texts import transfer_tag_text
from travelbot.bot.message import CarouselMessage
from travelbot.criteria import SearchValidationError, validate_criteria
from travelbot.models import FlightOffer, SearchOutcome
from travelbot.pricing import limit_outcome, select_outcome


def format_offer_text(offer: FlightOffer) -> str:
    """Legacy text layout, kept as the parity reference for tests.

    Imports the production detail lines and transfer tag from
    travelbot.bot.line, so the parity assertions below compare against
    the real rendering helpers instead of a local copy.
    """
    title = "✈️ 低價機票提醒："
    transfer_tag = transfer_tag_text(offer.stops)
    if transfer_tag:
        title = f"✈️ 低價機票提醒（{transfer_tag}）："
    return "\n".join(
        (
            title,
            *_offer_detail_lines(offer),
            f"查看 Google Flights：{offer.booking_url}",
        )
    )


class CriteriaValidationTests(unittest.TestCase):
    """The plan layer is gone: criteria itself is what the provider gets.

    These tests pin the validation that ``build_search_plan`` used to run
    (``validate_criteria``); ``TravelBotService.search`` now runs the same
    check on every criteria it resolves before touching the provider.
    """

    def test_AC1_criteria_carries_the_single_round_trip_pair(self) -> None:
        criteria = make_criteria(
            date_start=date(2027, 2, 8),
            date_end=date(2027, 3, 1),
        )
        validate_criteria(criteria, today=date(2027, 2, 1))
        self.assertEqual(criteria.origin, "TPE")
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.airlines, ())
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 3, 1))

    def test_AC3_rejects_past_start_and_reversed_dates(self) -> None:
        with self.assertRaises(SearchValidationError) as raised:
            validate_criteria(
                make_criteria(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 7),
                ),
                today=date(2027, 2, 1),
            )
        self.assertEqual(raised.exception.field, "date_start")
        with self.assertRaises(SearchValidationError) as raised:
            validate_criteria(
                make_criteria(
                    date_start=date(2027, 1, 31),
                    date_end=date(2027, 2, 7),
                ),
                today=date(2027, 2, 1),
            )
        self.assertEqual(raised.exception.field, "date_start")

    def test_AC2_accepts_departure_today_and_same_day_return(self) -> None:
        criteria = make_criteria(
            date_start=date(2027, 2, 1),
            date_end=date(2027, 2, 1),
        )
        validate_criteria(criteria, today=date(2027, 2, 1))
        self.assertEqual(criteria.date_start, date(2027, 2, 1))
        self.assertEqual(criteria.date_end, date(2027, 2, 1))


class LimitOutcomeTests(unittest.TestCase):
    def test_limits_offers_without_mutating_original_outcome(self) -> None:
        departure = date(2027, 2, 8)
        offers = tuple(
            make_offer(
                departure_date=departure,
                return_date=date(2027, 2, 15),
                total_price_twd=1000 + index,
            )
            for index in range(4)
        )
        outcome = select_outcome(
            (make_date_result(departure, offers=offers),)
        )
        limited = limit_outcome(outcome, 2)
        self.assertEqual(limited.status, "results")
        self.assertEqual(
            [offer.total_price_twd for offer in limited.offers],
            [1000, 1001],
        )
        self.assertEqual(len(outcome.offers), 4)
        self.assertEqual(
            [offer.total_price_twd for offer in outcome.offers],
            [1000, 1001, 1002, 1003],
        )

    def test_limit_at_or_above_offer_count_returns_same_outcome(self) -> None:
        departure = date(2027, 2, 8)
        outcome = select_outcome(
            (
                make_date_result(
                    departure,
                    offers=(make_offer(total_price_twd=1000),),
                ),
            )
        )
        self.assertIs(limit_outcome(outcome, 1), outcome)
        self.assertIs(limit_outcome(outcome, 25), outcome)

    def test_limit_preserves_failed_dates_and_error_message(self) -> None:
        outcome = SearchOutcome(
            status="results",
            offers=tuple(
                make_offer(total_price_twd=1000 + index)
                for index in range(3)
            ),
            failed_dates=(date(2027, 2, 9),),
            error_message="detail",
        )
        limited = limit_outcome(outcome, 1)
        self.assertEqual(len(limited.offers), 1)
        self.assertEqual(limited.failed_dates, (date(2027, 2, 9),))
        self.assertEqual(limited.error_message, "detail")


class SelectOutcomeTests(unittest.TestCase):
    def test_AC1_AC11_returns_all_offers_sorted_and_capped_at_twenty_five(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        offers = tuple(
            make_offer(
                departure_date=departure,
                return_date=date(2027, 3, 1),
                airline=f"Air {index}",
                airline_code="CI",
                departure_time=time(index % 24, 0),
                total_price_twd=20000 - index,
            )
            for index in range(23)
        )
        outcome = select_outcome(
            (make_date_result(departure, offers=offers),)
        )
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 23)
        prices = [offer.total_price_twd for offer in outcome.offers]
        self.assertEqual(prices, sorted(prices))
        self.assertEqual(prices[0], 19978)
        self.assertEqual(prices[-1], 20000)
        self.assertEqual(outcome.failed_dates, ())

    def test_AC1_AC11_caps_at_twenty_five_offers(self) -> None:
        departure = date(2027, 2, 8)
        offers = tuple(
            make_offer(
                departure_date=departure,
                return_date=date(2027, 2, 15),
                airline=f"Air {index}",
                airline_code="CI",
                total_price_twd=1000 + index,
            )
            for index in range(30)
        )
        outcome = select_outcome(
            (make_date_result(departure, offers=offers),)
        )
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 25)
        self.assertEqual(
            [offer.total_price_twd for offer in outcome.offers],
            list(range(1000, 1025)),
        )

    def test_AC2_AC11_small_result_sets_are_not_padded(self) -> None:
        departure = date(2027, 2, 8)
        offers = tuple(
            make_offer(total_price_twd=16000 + index)
            for index in range(8)
        )
        outcome = select_outcome(
            (make_date_result(departure, offers=offers),)
        )
        self.assertEqual(len(outcome.offers), 8)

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
            (make_date_result(departure, offers=offers),)
        )
        self.assertEqual(outcome.offers[0].airline_code, "CI")
        self.assertEqual(outcome.offers[0].departure_time, time(8, 0))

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
        )
        outcome = select_outcome(results)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        self.assertEqual(outcome.failed_dates, (date(2027, 2, 9),))

    def test_all_no_results_is_no_results(self) -> None:
        results = (
            make_date_result(date(2027, 2, 8), status="no_results"),
        )
        outcome = select_outcome(results)
        self.assertEqual(outcome.status, "no_results")
        self.assertEqual(outcome.offers, ())

    def test_error_without_offers_is_error(self) -> None:
        results = (
            make_date_result(date(2027, 2, 8), status="error"),
        )
        outcome = select_outcome(results)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.failed_dates, (date(2027, 2, 8),))


class OfferFormattingTests(unittest.TestCase):
    def test_text_layout_shows_outbound_details_and_total_only(self) -> None:
        offer = make_offer()
        text = format_offer_text(offer)
        self.assertIn("TPE ⇄ FUK｜台灣虎航", text)
        self.assertIn("去程 2027-02-08｜08:30–12:00", text)
        self.assertIn("回程 2027-02-13", text)
        self.assertIn("來回總價 NT$16,780", text)
        self.assertIn("查詢：", text)
        self.assertIn("來源：Google Flights", text)
        self.assertNotIn("去程 NT$", text)
        self.assertNotIn("回程 NT$", text)
        self.assertIn("回程航班明細以 Google Flights 為準", text)
        self.assertEqual(_offer_detail_lines(offer)[2], "回程 2027-02-13")

    def test_AC1_line_query_time_formats_as_yyyy_mm_dd_hh_mm(self) -> None:
        queried_at = datetime(
            2026,
            12,
            29,
            12,
            38,
            57,
            96043,
            tzinfo=ZoneInfo("Asia/Taipei"),
        )
        lines = _offer_detail_lines(make_offer(queried_at=queried_at))
        self.assertEqual(
            lines[-1], "來源：Google Flights｜查詢：2026-12-29 12:38"
        )
        self.assertNotIn(":57", lines[-1])
        self.assertNotIn("T12:38", lines[-1])
        # Keep the timestamp's own wall-clock time instead of converting zones.
        offset_queried_at = queried_at.replace(
            tzinfo=ZoneInfo("Asia/Kolkata")
        )
        offset_lines = _offer_detail_lines(
            make_offer(queried_at=offset_queried_at)
        )
        self.assertEqual(
            offset_lines[-1],
            "來源：Google Flights｜查詢：2026-12-29 12:38",
        )

    def test_AC3_line_shows_return_times_and_duration_when_present(self) -> None:
        offer = make_offer(
            return_departure_time=time(14, 0),
            return_arrival_time=time(16, 0),
            return_duration_minutes=120,
        )
        self.assertEqual(
            format_return_line(offer),
            "回程 2027-02-13｜14:00–16:00（2 小時）",
        )
        lines = _offer_detail_lines(offer)
        self.assertEqual(lines[2], "回程 2027-02-13｜14:00–16:00（2 小時）")
        bubble = build_offer_bubble(offer)
        self.assertIn(
            "回程 2027-02-13｜14:00–16:00（2 小時）",
            str(bubble["body"]),
        )

    def test_AC4_line_hides_partial_return_details(self) -> None:
        partial_cases = (
            {"return_departure_time": time(14, 0)},
            {"return_arrival_time": time(16, 0)},
            {"return_duration_minutes": 120},
            {
                "return_departure_time": time(14, 0),
                "return_arrival_time": time(16, 0),
            },
            {
                "return_departure_time": time(14, 0),
                "return_duration_minutes": 120,
            },
            {
                "return_arrival_time": time(16, 0),
                "return_duration_minutes": 120,
            },
            {
                "return_departure_time": time(14, 0),
                "return_arrival_time": time(16, 0),
                "return_duration_minutes": 0,
            },
            {
                "return_departure_time": time(14, 0),
                "return_arrival_time": time(16, 0),
                "return_duration_minutes": -5,
            },
            {
                "return_departure_time": time(14, 0),
                "return_arrival_time": time(16, 0),
                "return_duration_minutes": 2.5,
            },
            {
                "return_departure_time": time(14, 0),
                "return_arrival_time": time(16, 0),
                "return_duration_minutes": True,
            },
        )
        for fields in partial_cases:
            with self.subTest(fields=fields):
                offer = make_offer(**fields)
                self.assertEqual(format_return_line(offer), "回程 2027-02-13")
                self.assertEqual(
                    _offer_detail_lines(offer)[2], "回程 2027-02-13"
                )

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

    def test_AC21_carousel_alt_text_uses_offer_count_and_lowest_price(self) -> None:
        offers = (
            make_offer(total_price_twd=18000),
            make_offer(total_price_twd=16000),
        )
        text = carousel_alt_text(offers)
        self.assertEqual(
            text, "TPE ⇄ FUK 低價機票提醒：2 筆，最低 NT$16,000"
        )

    def test_AC12_five_offer_carousel_fits_line_limit_without_status_bubble(self) -> None:
        offers = tuple(
            make_offer(total_price_twd=16000 + offset)
            for offset in range(5)
        )
        carousel = build_offer_carousel(
            tuple(build_offer_bubble(offer) for offer in offers)
        )
        self.assertEqual(len(carousel["contents"]), 5)  # type: ignore[arg-type]
        self.assertTrue(flex_payload_fits(carousel))

    def test_AC13_telegram_text_omits_failed_dates_annotation(self) -> None:
        offer = make_offer()
        outcome = SearchOutcome(
            status="results",
            offers=(offer,),
            failed_dates=(date(2027, 2, 8),),
        )
        messages = compose_telegram(outcome)
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        text = compose_telegram(outcome)[0]
        self.assertNotIn("部分日期查價失敗", str(text))
        self.assertNotIn("⚠️", str(text))

    def test_AC6_transfer_offer_text_includes_tag_only_when_stops(self) -> None:
        direct = make_offer(stops=0)
        transfer = make_offer(stops=1)
        two_stops = make_offer(stops=2)
        self.assertNotIn("轉機 1 次", format_offer_text(direct))
        self.assertIn("轉機 1 次", format_offer_text(transfer))
        self.assertIn("轉機 2 次", format_offer_text(two_stops))
        self.assertNotIn(
            "轉機 1 次",
            json.dumps(build_offer_bubble(direct), ensure_ascii=False),
        )
        self.assertIn(
            "轉機 1 次",
            json.dumps(build_offer_bubble(transfer), ensure_ascii=False),
        )
        self.assertIn(
            "轉機 2 次",
            json.dumps(build_offer_bubble(two_stops), ensure_ascii=False),
        )


if __name__ == "__main__":
    unittest.main()
