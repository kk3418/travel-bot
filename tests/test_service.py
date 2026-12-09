from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.helpers import FakeFlightProvider, FakeLineClient, make_offer, make_settings
from travelbot.pricing import offer_identity
from travelbot.provider import UnconfiguredFlightProvider
from travelbot.service import SOURCE_UNCONFIGURED_MESSAGE, TravelBotService
from travelbot.store import NotificationStore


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

    async def test_unconfigured_search_is_explicit_and_never_uses_fares(self) -> None:
        service = TravelBotService(
            self.settings,
            UnconfiguredFlightProvider(),
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        outcome = await service.search(5)
        self.assertEqual(outcome.status, "unconfigured")
        messages = service.format_outcome_messages(outcome)
        self.assertEqual(tuple(message.text for message in messages), (SOURCE_UNCONFIGURED_MESSAGE,))
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "source_unconfigured")
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.store.schedule_status(self.now.date()), "source_unconfigured")

    async def test_startup_catchup_runs_once_after_configured_time(self) -> None:
        service = TravelBotService(
            self.settings,
            UnconfiguredFlightProvider(),
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        before_schedule = self.now.replace(hour=8, minute=59)
        not_due = await service.maybe_run_missed_schedule(before_schedule)
        self.assertEqual(not_due.status, "not_due")
        self.assertIsNone(self.store.schedule_status(self.now.date()))

        after_schedule = self.now.replace(hour=9, minute=1)
        caught_up = await service.maybe_run_missed_schedule(after_schedule)
        self.assertEqual(caught_up.status, "source_unconfigured")
        repeated = await service.maybe_run_missed_schedule(after_schedule)
        self.assertEqual(repeated.status, "already_run")

    async def test_fake_provider_results_are_filtered_in_test_harness(self) -> None:
        provider = FakeFlightProvider((make_offer(total_price=Decimal("12000")),))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        outcome = await service.search(5)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        self.assertEqual(outcome.offers[0].total_price_twd, 12000)
        self.assertEqual(provider.requests[0].trip_days, 5)

    async def test_daily_push_deduplicates_same_price_and_allows_lower_price(self) -> None:
        provider = FakeFlightProvider((make_offer(total_price=Decimal("11000")),))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        self.assertEqual(len(self.line.pushes), 1)
        second = await service.run_daily_search(self.now)
        self.assertEqual(second.status, "already_run")
        self.assertEqual(len(self.line.pushes), 1)

        next_day = self.now.replace(day=10)
        provider.offers = (make_offer(total_price=Decimal("10000")),)
        third = await service.run_daily_search(next_day)
        self.assertEqual(third.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)

    async def test_different_airline_is_a_distinct_notifiable_itinerary(self) -> None:
        provider = FakeFlightProvider((make_offer(airline="Example Air"),))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")

        provider.offers = (make_offer(airline="Other Air"),)
        next_day = self.now.replace(day=10)
        second = await service.run_daily_search(next_day)
        self.assertEqual(second.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)

    async def test_same_batch_duplicates_keep_only_the_lowest_fare(self) -> None:
        lower = make_offer(total_price=Decimal("10000"))
        higher = make_offer(total_price=Decimal("11000"))
        provider = FakeFlightProvider((higher, lower))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        result = await service.run_daily_search(self.now)

        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 1)
        self.assertEqual(len(self.line.pushes), 1)
        self.assertIn("NT$10,000", self.line.pushes[0][1])
        self.assertNotIn("NT$11,000", self.line.pushes[0][1])

    async def test_daily_push_sends_all_offers_in_batches_of_five(self) -> None:
        offers = tuple(
            make_offer(
                total_price=Decimal(str(6000 + index * 1000)),
                flight_numbers=(f"EA{index:03d}", f"EA{index + 100:03d}"),
            )
            for index in range(6)
        )
        provider = FakeFlightProvider(offers)
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        first = await service.run_daily_search(self.now)

        self.assertEqual(first.status, "notified")
        self.assertEqual(first.matches, 6)
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 1])
        self.assertEqual(len(self.line.pushes), 6)
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers
            )
        )
        next_day = self.now.replace(day=10)
        second = await service.run_daily_search(next_day)
        self.assertEqual(second.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 6)

    async def test_overlong_booking_link_is_not_pushed_or_recorded(self) -> None:
        offer = make_offer(
            booking_url="https://booking.example/" + ("x" * 6000),
            link_provider="aggregator",
        )
        provider = FakeFlightProvider((offer,))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        result = await service.run_daily_search(self.now)

        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(self.line.pushes, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offer)))

    async def test_single_oversized_offer_is_skipped_without_blocking_others(self) -> None:
        oversized = make_offer(
            total_price=Decimal("6000"),
            flight_numbers=("EA600", "EA601"),
            booking_url="https://booking.example/" + ("x" * 6000),
            link_provider="aggregator",
        )
        deliverable = make_offer(
            total_price=Decimal("7000"),
            flight_numbers=("EA700", "EA701"),
        )
        provider = FakeFlightProvider((oversized, deliverable))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        with self.assertLogs("travelbot.service", level="WARNING") as captured:
            result = await service.run_daily_search(self.now)

        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 1)
        self.assertEqual(len(self.line.pushes), 1)
        self.assertIn("EA700", self.line.pushes[0][1])
        self.assertNotIn("EA600", self.line.pushes[0][1])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(oversized)))
        self.assertEqual(self.store.lowest_notified_price(offer_identity(deliverable)), 7000)
        self.assertTrue(any("Skipped 1" in message for message in captured.output))

    async def test_near_limit_offer_is_sent_as_complete_message_object(self) -> None:
        near_limit = make_offer(
            total_price=Decimal("6000"),
            flight_numbers=("EA600", "EA601"),
            booking_url="https://booking.example/" + ("x" * 4700),
            link_provider="aggregator",
        )
        additional = make_offer(
            total_price=Decimal("7000"),
            flight_numbers=("EA700", "EA701"),
        )
        provider = FakeFlightProvider((near_limit, additional))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        result = await service.run_daily_search(self.now)

        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 2)
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(len(self.line.push_requests[0][1]), 2)
        self.assertIn(near_limit.booking_url, "\n".join(text for _, text in self.line.pushes))
        self.assertEqual(self.store.lowest_notified_price(offer_identity(near_limit)), 6000)
        self.assertEqual(self.store.lowest_notified_price(offer_identity(additional)), 7000)

    async def test_failed_scheduled_push_batch_stops_and_retries_unsent_offers(self) -> None:
        offers = tuple(
            make_offer(
                total_price=Decimal(str(6000 + index * 1000)),
                flight_numbers=(f"EA{index:03d}", f"EA{index + 100:03d}"),
            )
            for index in range(7)
        )
        provider = FakeFlightProvider(offers)
        self.line.fail_push_request_at = 2
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "delivery_error")
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 2])
        self.assertEqual(len(self.line.pushes), 5)
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers[:5]
            )
        )
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is None
                for offer in offers[5:]
            )
        )

        self.line.fail_push_request_at = None
        retry = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(retry.status, "notified")
        self.assertEqual(retry.matches, 2)
        self.assertEqual(len(self.line.pushes), 7)
        self.assertEqual(len(self.line.push_requests[-1][1]), 2)

    async def test_manual_query_batches_and_records_each_successful_result(self) -> None:
        offers = tuple(
            make_offer(
                total_price=Decimal(str(6000 + index * 1000)),
                flight_numbers=(f"EA{index:03d}", f"EA{index + 100:03d}"),
            )
            for index in range(7)
        )
        provider = FakeFlightProvider(offers)
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        await service.handle_immediate_query("reply-token", "U-requester", 5)

        self.assertEqual([len(messages) for _, messages in self.line.reply_requests], [5])
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [2])
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers
            )
        )
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 2)

    async def test_manual_query_warns_about_oversized_offer_without_recording_it(self) -> None:
        oversized = make_offer(
            flight_numbers=("EA600", "EA601"),
            total_price=Decimal("6000"),
            booking_url="https://booking.example/" + ("x" * 6000),
            link_provider="aggregator",
        )
        deliverable = make_offer(
            flight_numbers=("EA700", "EA701"),
            total_price=Decimal("7000"),
        )
        provider = FakeFlightProvider((oversized, deliverable))
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        await service.handle_immediate_query("reply-token", "U-requester", 5)

        self.assertEqual(len(self.line.reply_requests), 1)
        texts = self.line.reply_requests[0][1]
        self.assertEqual(len(texts), 2)
        self.assertTrue(any("1 筆航班" in text and "已略過" in text for text in texts))
        self.assertTrue(any("EA700" in text for text in texts))
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(oversized)))
        self.assertEqual(self.store.lowest_notified_price(offer_identity(deliverable)), 7000)

    async def test_fast_query_reply_failure_stops_all_batches_without_dedup(self) -> None:
        offers = tuple(
            make_offer(
                flight_numbers=(f"EA{index:03d}", f"EA{index + 100:03d}"),
                total_price=Decimal(str(1000 + index * 1000)),
            )
            for index in range(7)
        )
        provider = FakeFlightProvider(offers)
        self.line.fail_reply_request_at = 1
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        await service.handle_immediate_query("reply-token", "U-requester", 5)

        self.assertEqual(len(self.line.reply_requests), 1)
        self.assertEqual(self.line.push_requests, [])
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is None
                for offer in offers
            )
        )

    async def test_slow_query_ack_failure_stops_without_result_push(self) -> None:
        provider = FakeFlightProvider((make_offer(),))
        self.line.fail_reply_request_at = 1
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await service.handle_immediate_query("reply-token", "U-requester", 5)
        self.assertEqual(self.line.reply_requests, [("reply-token", ("查詢中，完成後會再傳送結果。",))])
        self.assertEqual(self.line.push_requests, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(provider.offers[0])))

    async def test_slow_query_pushes_all_results_in_batches_after_one_ack(self) -> None:
        offers = tuple(
            make_offer(
                flight_numbers=(f"EA{index:03d}", f"EA{index + 100:03d}"),
                total_price=Decimal(str(1000 + index * 1000)),
            )
            for index in range(7)
        )
        provider = FakeFlightProvider(offers)
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await service.handle_immediate_query("reply-token", "U-requester", 5)

        self.assertEqual(
            self.line.reply_requests,
            [("reply-token", ("查詢中，完成後會再傳送結果。",))],
        )
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 2])
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers
            )
        )

    async def test_failed_immediate_push_batch_stops_and_keeps_unsent_results(self) -> None:
        offers = tuple(
            make_offer(
                flight_numbers=(f"EA{index:03d}", f"EA{index + 100:03d}"),
                total_price=Decimal(str(1000 + index * 1000)),
            )
            for index in range(11)
        )
        provider = FakeFlightProvider(offers)
        self.line.fail_push_request_at = 2
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )

        await service.handle_immediate_query("reply-token", "U-requester", 5)

        self.assertEqual([len(messages) for _, messages in self.line.reply_requests], [5])
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 1])
        self.assertEqual(len(self.line.pushes), 5)
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers[:10]
            )
        )
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offers[10])))

    async def test_slow_query_acks_then_pushes_using_mock_line_transport(self) -> None:
        class GatedProvider(FakeFlightProvider):
            def __init__(self) -> None:
                super().__init__((make_offer(total_price=Decimal("10000")),))
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def search(self, request):
                self.started.set()
                await self.release.wait()
                return self.offers

        provider = GatedProvider()
        service = TravelBotService(
            self.settings,
            provider,
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            task = asyncio.create_task(
                service.handle_immediate_query("reply-token", "U-requester", 5)
            )
            await self.line.reply_event.wait()
            self.assertEqual(
                self.line.replies,
                [("reply-token", "查詢中，完成後會再傳送結果。")],
            )
            await provider.started.wait()
            provider.release.set()
            await task
        self.assertEqual(len(self.line.pushes), 1)
        self.assertEqual(self.line.pushes[0][0], "U-requester")
        self.assertIn("NT$10,000", self.line.pushes[0][1])


if __name__ == "__main__":
    unittest.main()
