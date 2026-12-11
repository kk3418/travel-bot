from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.helpers import FakeFlightProvider, FakeLineClient, make_offer, make_settings
from travelbot.models import RouteSearchResult
from travelbot.pricing import offer_identity
from travelbot.provider import UnconfiguredFlightProvider
from travelbot.service import SOURCE_UNCONFIGURED_MESSAGE, TravelBotService
from travelbot.store import NotificationStore
from travelbot.tigerair import build_booking_url


def overlong_url(
    departure_date=date(2027, 1, 10), return_date=date(2027, 1, 15)
) -> str:
    return (
        build_booking_url("TPE", "NRT", departure_date, return_date)
        + "#"
        + ("x" * 6000)
    )


def offer_series(count: int, *, start_price: int = 6000):
    start = date(2027, 1, 10)
    return tuple(
        make_offer(
            total_price=Decimal(str(start_price + index * 1000)),
            departure_date=start + timedelta(days=index),
            return_date=start + timedelta(days=index + 5),
        )
        for index in range(count)
    )


class TravelBotServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.settings = make_settings(root)
        self.store = NotificationStore(root / "state.sqlite3")
        self.line = FakeLineClient()
        self.now = datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    async def asyncTearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def service(self, provider) -> TravelBotService:
        return TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

    async def test_unconfigured_search_is_explicit_and_never_uses_fares(self) -> None:
        service = self.service(UnconfiguredFlightProvider())
        outcome = await service.search(5)
        self.assertEqual(outcome.status, "unconfigured")
        messages = service.format_outcome_messages(outcome)
        self.assertEqual(
            tuple(message.text for message in messages), (SOURCE_UNCONFIGURED_MESSAGE,)
        )
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "source_unconfigured")
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.store.schedule_status(self.now.date()), "source_unconfigured")

    async def test_startup_catchup_runs_once_after_configured_time(self) -> None:
        service = self.service(UnconfiguredFlightProvider())
        not_due = await service.maybe_run_missed_schedule(self.now.replace(hour=8, minute=59))
        self.assertEqual(not_due.status, "not_due")
        self.assertIsNone(self.store.schedule_status(self.now.date()))
        caught_up = await service.maybe_run_missed_schedule(self.now.replace(hour=9, minute=1))
        self.assertEqual(caught_up.status, "source_unconfigured")
        repeated = await service.maybe_run_missed_schedule(self.now.replace(hour=9, minute=1))
        self.assertEqual(repeated.status, "already_run")

    async def test_fake_provider_results_are_filtered_and_manual_mode_is_forwarded(self) -> None:
        provider = FakeFlightProvider((make_offer(total_price=Decimal("12000")),))
        outcome = await self.service(provider).search(5, manual=True)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        self.assertEqual(outcome.offers[0].reference_total_twd, 12000)
        self.assertEqual(provider.requests[0].trip_days, 5)
        self.assertEqual(provider.manual_flags, [True])

    async def test_daily_push_deduplicates_same_price_and_allows_lower_price(self) -> None:
        provider = FakeFlightProvider((make_offer(total_price=Decimal("11000")),))
        service = self.service(provider)
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        self.assertEqual(len(self.line.pushes), 1)
        second = await service.run_daily_search(self.now)
        self.assertEqual(second.status, "already_run")
        next_day = self.now.replace(day=10)
        provider.offers = (make_offer(total_price=Decimal("10000")),)
        third = await service.run_daily_search(next_day)
        self.assertEqual(third.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)

    async def test_different_airline_is_a_distinct_notifiable_itinerary(self) -> None:
        provider = FakeFlightProvider((make_offer(airline="Example Air"),))
        service = self.service(provider)
        await service.run_daily_search(self.now)
        provider.offers = (make_offer(airline="Other Air"),)
        second = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(second.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)

    async def test_same_batch_duplicates_keep_only_the_lowest_reference_total(self) -> None:
        lower = make_offer(total_price=Decimal("10000"))
        higher = make_offer(total_price=Decimal("11000"))
        result = await self.service(FakeFlightProvider((higher, lower))).run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 1)
        self.assertIn("NT$10,000", self.line.pushes[0][1])
        self.assertNotIn("NT$11,000", self.line.pushes[0][1])

    async def test_daily_push_sends_all_offers_in_batches_of_five(self) -> None:
        offers = offer_series(6)
        provider = FakeFlightProvider(offers)
        service = self.service(provider)
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        self.assertEqual(first.matches, 6)
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 1])
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is not None for offer in offers)
        )
        second = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(second.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 6)

    async def test_overlong_booking_link_is_not_pushed_or_recorded(self) -> None:
        offer = make_offer(booking_url=overlong_url())
        result = await self.service(FakeFlightProvider((offer,))).run_daily_search(self.now)
        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(self.line.pushes, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offer)))

    async def test_single_oversized_offer_is_skipped_without_blocking_others(self) -> None:
        oversized = make_offer(
            departure_date=date(2027, 1, 11),
            return_date=date(2027, 1, 16),
            booking_url=overlong_url(date(2027, 1, 11), date(2027, 1, 16)),
        )
        deliverable = make_offer(total_price=Decimal("7000"))
        with self.assertLogs("travelbot.service", level="WARNING") as captured:
            result = await self.service(
                FakeFlightProvider((oversized, deliverable))
            ).run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 1)
        self.assertIn("2027-01-10", self.line.pushes[0][1])
        self.assertNotIn("2027-01-11", self.line.pushes[0][1])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(oversized)))
        self.assertEqual(self.store.lowest_notified_price(offer_identity(deliverable)), 7000)
        self.assertTrue(any("Skipped 1" in message for message in captured.output))

    async def test_failed_scheduled_push_batch_stops_and_retries_unsent_offers(self) -> None:
        offers = offer_series(7)
        provider = FakeFlightProvider(offers)
        self.line.fail_push_request_at = 2
        service = self.service(provider)
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "delivery_error")
        self.assertEqual(len(self.line.pushes), 5)
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is not None for offer in offers[:5])
        )
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is None for offer in offers[5:])
        )
        self.line.fail_push_request_at = None
        retry = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(retry.status, "notified")
        self.assertEqual(retry.matches, 2)
        self.assertEqual(len(self.line.pushes), 7)

    async def test_manual_query_batches_records_results_and_scheduled_query_dedupes(self) -> None:
        offers = offer_series(7)
        provider = FakeFlightProvider(offers)
        service = self.service(provider)
        await service.handle_immediate_query("reply-token", "U-requester", 5)
        self.assertEqual([len(messages) for _, messages in self.line.reply_requests], [5])
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [2])
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is not None for offer in offers)
        )
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 2)

    async def test_immediate_query_is_not_suppressed_by_notification_history(self) -> None:
        provider = FakeFlightProvider((make_offer(),))
        service = self.service(provider)
        await service.handle_immediate_query("reply-1", "U-requester", 5)
        await service.handle_immediate_query("reply-2", "U-requester", 5)
        self.assertEqual(len(self.line.replies), 2)
        self.assertTrue(all("每日價格指標" in text for _, text in self.line.replies))

    async def test_manual_query_warns_about_oversized_offer_without_recording_it(self) -> None:
        oversized = make_offer(booking_url=overlong_url())
        deliverable = make_offer(
            departure_date=date(2027, 1, 11),
            return_date=date(2027, 1, 16),
            total_price=Decimal("7000"),
        )
        await self.service(FakeFlightProvider((oversized, deliverable))).handle_immediate_query(
            "reply-token", "U-requester", 5
        )
        texts = self.line.reply_requests[0][1]
        self.assertEqual(len(texts), 2)
        self.assertTrue(any("1 筆每日價格" in text and "已略過" in text for text in texts))
        self.assertTrue(any("2027-01-11" in text for text in texts))
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(oversized)))
        self.assertEqual(self.store.lowest_notified_price(offer_identity(deliverable)), 7000)

    async def test_fast_query_reply_failure_stops_all_batches_without_dedup(self) -> None:
        offers = offer_series(7, start_price=1000)
        self.line.fail_reply_request_at = 1
        await self.service(FakeFlightProvider(offers)).handle_immediate_query(
            "reply-token", "U-requester", 5
        )
        self.assertEqual(self.line.push_requests, [])
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is None for offer in offers)
        )

    async def test_slow_query_ack_failure_stops_without_result_push(self) -> None:
        provider = FakeFlightProvider((make_offer(),))
        self.line.fail_reply_request_at = 1
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await self.service(provider).handle_immediate_query("reply-token", "U-requester", 5)
        self.assertEqual(self.line.reply_requests, [("reply-token", ("查詢中，完成後會再傳送結果。",))])
        self.assertEqual(self.line.push_requests, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(provider.offers[0])))

    async def test_slow_query_pushes_all_results_in_batches_after_one_ack(self) -> None:
        offers = offer_series(7, start_price=1000)
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await self.service(FakeFlightProvider(offers)).handle_immediate_query(
                "reply-token", "U-requester", 5
            )
        self.assertEqual(self.line.reply_requests, [("reply-token", ("查詢中，完成後會再傳送結果。",))])
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 2])
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is not None for offer in offers)
        )

    async def test_failed_immediate_push_batch_stops_and_keeps_unsent_results(self) -> None:
        offers = offer_series(11, start_price=1000)
        self.line.fail_push_request_at = 2
        await self.service(FakeFlightProvider(offers)).handle_immediate_query(
            "reply-token", "U-requester", 5
        )
        self.assertEqual(len(self.line.replies), 5)
        self.assertEqual(len(self.line.pushes), 5)
        self.assertTrue(
            all(self.store.lowest_notified_price(offer_identity(offer)) is not None for offer in offers[:10])
        )
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offers[10])))

    async def test_mixed_route_failure_preserves_success_and_records_route_details(self) -> None:
        offer = make_offer()
        provider = FakeFlightProvider()
        provider.route_results = (
            RouteSearchResult("tokyo-5-days", "TPE", "NRT", "ok", (offer,)),
            RouteSearchResult("tokyo-5-days", "TPE", "HND", "error", error_message="boom"),
            RouteSearchResult("tokyo-5-days", "TSA", "NRT", "unsupported"),
            RouteSearchResult("tokyo-5-days", "TSA", "HND", "unsupported"),
        )
        service = self.service(provider)
        outcome = await service.search(5)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        texts = tuple(message.text for message in service.format_outcome_messages(outcome))
        self.assertTrue(any("每日價格參考合計" in text for text in texts))
        self.assertTrue(any("TPE ⇄ HND：來源錯誤" in text for text in texts))
        self.assertFalse(any("查無符合條件" in text for text in texts))
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "notified_partial")
        self.assertEqual(len(self.line.pushes), 1)
        details = self.store.schedule_route_statuses(self.now.date())
        self.assertIn(("tokyo-5-days", "TPE", "HND", "error", "boom"), details)
        self.assertIn(("tokyo-5-days", "TSA", "NRT", "unsupported", ""), details)

    async def test_filtering_failure_is_isolated_to_its_route(self) -> None:
        bad = make_offer(destination="NRT")
        object.__setattr__(bad, "outbound_amount", "not-a-decimal")
        good = make_offer(destination="HND")
        outcome = await self.service(FakeFlightProvider((bad, good))).search(5)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        by_route = {
            (result.origin, result.destination): result
            for result in outcome.route_results
        }
        self.assertEqual(by_route[("TPE", "NRT")].status, "error")
        self.assertEqual(by_route[("TPE", "HND")].status, "ok")

    async def test_only_unsupported_routes_report_no_source_not_no_results(self) -> None:
        provider = FakeFlightProvider()
        provider.route_results = tuple(
            RouteSearchResult("tokyo-5-days", origin, destination, "unsupported")
            for origin in ("TPE", "TSA")
            for destination in ("NRT", "HND")
        )
        outcome = await self.service(provider).search(5)
        self.assertEqual(outcome.status, "unconfigured")
        texts = tuple(message.text for message in self.service(provider).format_outcome_messages(outcome))
        self.assertTrue(all("尚無可用查價來源" in text for text in texts))
        self.assertFalse(any("查無符合條件" in text for text in texts))

    async def test_missing_provider_route_is_source_error_not_empty_result(self) -> None:
        provider = FakeFlightProvider()
        provider.route_results = ()
        outcome = await self.service(provider).search(5)
        self.assertEqual(outcome.status, "error")
        self.assertTrue(
            all(result.error_message == "Provider omitted a requested route." for result in outcome.route_results)
        )
        texts = tuple(message.text for message in self.service(provider).format_outcome_messages(outcome))
        self.assertFalse(any("查無符合條件" in text for text in texts))

    async def test_all_supported_routes_empty_is_no_results(self) -> None:
        outcome = await self.service(FakeFlightProvider()).search(5)
        self.assertEqual(outcome.status, "no_results")
        texts = tuple(message.text for message in self.service(FakeFlightProvider()).format_outcome_messages(outcome))
        self.assertEqual(texts, ("查無符合條件的機票",))


if __name__ == "__main__":
    unittest.main()
