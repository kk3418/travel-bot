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
        self.assertEqual(service.format_outcome(outcome), SOURCE_UNCONFIGURED_MESSAGE)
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

    async def test_only_delivered_offers_are_recorded(self) -> None:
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
        self.assertEqual(first.matches, 5)
        self.assertEqual(len(self.line.pushes), 1)
        omitted_identity = offer_identity(offers[5])
        self.assertIsNone(self.store.lowest_notified_price(omitted_identity))
        self.assertIn("另有 1 筆", self.line.pushes[0][1])

        next_day = self.now.replace(day=10)
        second = await service.run_daily_search(next_day)
        self.assertEqual(second.status, "notified")
        self.assertEqual(second.matches, 1)
        self.assertEqual(len(self.line.pushes), 2)
        self.assertIn("EA005", self.line.pushes[1][1])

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
