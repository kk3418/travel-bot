from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    make_offer,
    make_priced,
    make_settings,
    message_text_content,
)
from travelbot.config import Destination, Settings
from travelbot.constants import (
    CAROUSEL_MAX_PAGES,
    LINE_MAX_FLEX_JSON_BYTES,
    LINE_MAX_URI_CHARS,
)
from travelbot.models import OutboundMessage, PricedOffer, RouteSearchResult, SearchOutcome
from travelbot.pricing import offer_identity
from travelbot.provider import UnconfiguredFlightProvider
from travelbot.service import (
    SOURCE_UNCONFIGURED_MESSAGE,
    TravelBotService,
    exceeds_message_limit,
)
from travelbot.store import NotificationStore
from travelbot.tigerair import build_booking_url


def overlong_url(
    departure_date=date(2027, 1, 10), return_date=date(2027, 1, 15)
) -> str:
    # Exceeds the 10,000-character uri-action limit, which is the only LINE
    # length limit a bubble page still faces.
    return (
        build_booking_url("TPE", "NRT", departure_date, return_date)
        + "#"
        + ("x" * (LINE_MAX_URI_CHARS + 1))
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


def locations_settings(root: Path, airports: tuple[str, ...]) -> Settings:
    """Settings whose destinations are `airports` Japan locations (no monitors)."""
    destinations = {
        f"loc{index}": Destination(
            id=f"loc{index}",
            name=f"地點{index}",
            region="日本",
            airports=(airport,),
        )
        for index, airport in enumerate(airports)
    }
    settings = make_settings(root, monitors=())
    return replace(settings, destinations=destinations, monitors=())


def multi_region_settings(
    root: Path, regions: tuple[tuple[str, tuple[str, ...]], ...]
) -> Settings:
    """Settings with locations spread over several regions (no monitors)."""
    destinations: dict[str, Destination] = {}
    index = 0
    for region, airports in regions:
        for airport in airports:
            destination_id = f"loc{index}"
            destinations[destination_id] = Destination(
                id=destination_id,
                name=f"地點{index}",
                region=region,
                airports=(airport,),
            )
            index += 1
    settings = make_settings(root, monitors=())
    return replace(settings, destinations=destinations, monitors=())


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
        content = message_text_content(self.line.pushes[0][1])
        self.assertIn("NT$10,000", content)
        self.assertNotIn("NT$11,000", content)

    async def test_immediate_query_compares_airports_within_one_location(self) -> None:
        hnd = make_offer(
            destination="HND",
            departure_date=date(2027, 1, 12),
            return_date=date(2027, 1, 17),
            total_price=Decimal("8000"),
        )
        nrt = make_offer(destination="NRT", total_price=Decimal("11000"))
        kix = make_offer(
            destination="KIX",
            departure_date=date(2027, 1, 13),
            return_date=date(2027, 1, 18),
            total_price=Decimal("9000"),
        )
        provider = FakeFlightProvider((nrt, hnd, kix))
        service = self.service(provider)
        await service.handle_immediate_query("reply-token", "U-requester", 5)
        messages = self.line.reply_requests[0][1]
        self.assertEqual(len(messages), 3)
        carousel = messages[0]
        self.assertIsNotNone(carousel.flex)
        content = message_text_content(carousel)
        self.assertEqual(
            sum("每日價格參考合計" in message_text_content(message) for message in messages),
            1,
        )
        self.assertNotIn("NT$11,000", content)
        self.assertIn("HND", content)
        self.assertIn("NT$8,000", content)
        self.assertTrue(any("NT$9,000" in message_text_content(m) and "KIX" in message_text_content(m) for m in messages))
        self.assertEqual(
            sum("查無符合條件的機票" in message_text_content(message) for message in messages),
            2,
        )

    async def test_each_location_gets_exactly_one_lowest_price_page(self) -> None:
        airports = ("NRT", "KIX", "FUK")
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            offer
            for index, airport in enumerate(airports)
            for offer in (
                make_offer(
                    destination=airport,
                    total_price=Decimal(str(9000 + index * 100)),
                ),
                make_offer(
                    destination=airport,
                    departure_date=date(2027, 1, 11),
                    return_date=date(2027, 1, 16),
                    total_price=Decimal(str(7000 + index * 100)),
                ),
            )
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(offers),
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        await service.handle_immediate_query("reply-token", "U-requester", 5)
        messages = self.line.reply_requests[0][1]
        self.assertEqual(len(messages), 1)
        carousel = messages[0]
        self.assertIsNotNone(carousel.flex)
        pages = carousel.flex["contents"]
        self.assertEqual(len(pages), 3)
        for airport, cheap in zip(airports, ("NT$7,000", "NT$7,100", "NT$7,200")):
            matching = [
                page for page in pages
                if airport in str(page)
            ]
            self.assertEqual(len(matching), 1)
            self.assertIn(cheap, str(matching[0]))

    async def test_daily_push_groups_a_region_into_one_carousel_and_records_all_pages(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO")
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            make_offer(
                destination=airport,
                total_price=Decimal(str(6000 + index * 1000)),
            )
            for index, airport in enumerate(airports)
        )
        service = TravelBotService(
            settings, FakeFlightProvider(offers), self.line, self.store, clock=lambda: self.now
        )
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        self.assertEqual(first.matches, 6)
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [1])
        pushed = self.line.pushes[0][1]
        self.assertIsNotNone(pushed.flex)
        self.assertEqual(len(pushed.flex["contents"]), 6)
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers
            )
        )
        second = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(second.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 1)

    async def test_region_with_more_than_eight_pages_splits_without_loss_or_duplication(self) -> None:
        airports = tuple(f"AP{index:02d}" for index in range(9))
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            make_offer(
                destination=airport,
                total_price=Decimal(str(6000 + index * 100)),
            )
            for index, airport in enumerate(airports)
        )
        service = TravelBotService(
            settings, FakeFlightProvider(offers), self.line, self.store, clock=lambda: self.now
        )
        result = await service.run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 9)
        self.assertEqual(len(self.line.pushes), 2)
        first, second = (message for _, message in self.line.pushes)
        self.assertLessEqual(len(first.flex["contents"]), CAROUSEL_MAX_PAGES)
        self.assertLessEqual(len(second.flex["contents"]), CAROUSEL_MAX_PAGES)
        combined = str(first.flex["contents"]) + str(second.flex["contents"])
        for offer in offers:
            self.assertEqual(combined.count(offer.booking_url), 1)

    async def test_daily_push_sends_only_each_location_lowest_price_page(self) -> None:
        airports = ("NRT", "KIX")
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = (
            make_offer(destination="NRT", total_price=Decimal("10000")),
            make_offer(
                destination="NRT",
                total_price=Decimal("8000"),
                departure_date=date(2027, 1, 11),
                return_date=date(2027, 1, 16),
            ),
            make_offer(destination="KIX", total_price=Decimal("9000")),
        )
        service = TravelBotService(
            settings, FakeFlightProvider(offers), self.line, self.store, clock=lambda: self.now
        )
        result = await service.run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 2)
        self.assertEqual(len(self.line.pushes), 1)
        content = message_text_content(self.line.pushes[0][1])
        self.assertIn("NT$8,000", content)
        self.assertNotIn("NT$10,000", content)
        self.assertIn("NT$9,000", content)
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offers[0])))

    async def test_overlong_booking_link_is_not_pushed_or_recorded(self) -> None:
        offer = make_offer(booking_url=overlong_url())
        result = await self.service(FakeFlightProvider((offer,))).run_daily_search(self.now)
        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(self.line.pushes, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offer)))

    async def test_oversized_location_lowest_stops_scheduled_push(self) -> None:
        oversized = make_offer(
            departure_date=date(2027, 1, 11),
            return_date=date(2027, 1, 16),
            total_price=Decimal("3000"),
            booking_url=overlong_url(date(2027, 1, 11), date(2027, 1, 16)),
        )
        deliverable = make_offer(total_price=Decimal("7000"))
        with self.assertLogs("travelbot.service", level="WARNING") as captured:
            result = await self.service(
                FakeFlightProvider((oversized, deliverable))
            ).run_daily_search(self.now)
        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(self.line.pushes, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(oversized)))
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(deliverable)))
        self.assertTrue(any("Skipped 1" in message for message in captured.output))

    async def test_failed_scheduled_push_batch_stops_and_retries_unsent_offers(self) -> None:
        airports = tuple(f"AP{index:02d}" for index in range(41))
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            make_offer(destination=airport, total_price=Decimal(str(6000 + index * 100)))
            for index, airport in enumerate(airports)
        )
        provider = FakeFlightProvider(offers)
        self.line.fail_push_request_at = 2
        service = TravelBotService(
            settings, provider, self.line, self.store, clock=lambda: self.now
        )
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "delivery_error")
        # Forty-one pages split into six carousels; the first request carries
        # five messages (forty pages) and is recorded, the second request
        # fails and its page stays pending for the next run.
        self.assertEqual(len(self.line.pushes), 5)
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers[:40]
            )
        )
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offers[40])))
        self.line.fail_push_request_at = None
        retry = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(retry.status, "notified")
        self.assertEqual(retry.matches, 1)
        self.assertEqual(len(self.line.pushes), 6)

    async def test_manual_query_sends_one_message_per_location_and_schedule_dedupes(self) -> None:
        offers = offer_series(7)
        provider = FakeFlightProvider(offers)
        service = self.service(provider)
        await service.handle_immediate_query("reply-token", "U-requester", 5)
        self.assertEqual([len(messages) for _, messages in self.line.reply_requests], [4])
        self.assertEqual(self.line.push_requests, [])
        messages = self.line.reply_requests[0][1]
        self.assertIn("NT$6,000", message_text_content(messages[0]))
        self.assertNotIn("NT$7,000", message_text_content(messages[0]))
        self.assertEqual(
            sum(
                "查無符合條件的機票" in message_text_content(message)
                for message in messages
            ),
            3,
        )
        self.assertEqual(
            self.store.lowest_notified_price(offer_identity(offers[0])), 6000
        )
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offers[1])))
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "no_new_offers")
        self.assertEqual(len(self.line.pushes), 0)

    async def test_immediate_query_is_not_suppressed_by_notification_history(self) -> None:
        provider = FakeFlightProvider((make_offer(),))
        service = self.service(provider)
        await service.handle_immediate_query("reply-1", "U-requester", 5)
        await service.handle_immediate_query("reply-2", "U-requester", 5)
        self.assertEqual(len(self.line.reply_requests), 2)
        for _, messages in self.line.reply_requests:
            contents = [message_text_content(message) for message in messages]
            self.assertTrue(any("每日價格參考合計" in content for content in contents))
            self.assertTrue(any("查無符合條件的機票" in content for content in contents))

    async def test_manual_query_skips_oversized_lowest_without_recording_it(self) -> None:
        oversized = make_offer(total_price=Decimal("3000"), booking_url=overlong_url())
        deliverable = make_offer(
            departure_date=date(2027, 1, 11),
            return_date=date(2027, 1, 16),
            total_price=Decimal("7000"),
        )
        await self.service(FakeFlightProvider((oversized, deliverable))).handle_immediate_query(
            "reply-token", "U-requester", 5
        )
        messages = self.line.reply_requests[0][1]
        self.assertEqual(len(messages), 4)
        contents = [message_text_content(message) for message in messages]
        self.assertTrue(any("1 筆每日價格" in content and "已略過" in content for content in contents))
        self.assertTrue(all("2027-01-11" not in content for content in contents))
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(oversized)))
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(deliverable)))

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
        ack = self.line.reply_requests[0]
        self.assertEqual(ack[0], "reply-token")
        self.assertEqual(len(ack[1]), 1)
        self.assertEqual(ack[1][0].text, "查詢中，完成後會再傳送結果。")
        self.assertEqual(self.line.push_requests, [])
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(provider.offers[0])))

    async def test_slow_query_pushes_all_results_in_batches_after_one_ack(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO", "SDJ", "MMB", "AOJ")
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            make_offer(
                destination=airport,
                total_price=Decimal(str(1000 + index * 100)),
            )
            for index, airport in enumerate(airports[:3])
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(offers),
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await service.handle_immediate_query(
                "reply-token", "U-requester", 5
            )
        ack = self.line.reply_requests[0]
        self.assertEqual(ack[0], "reply-token")
        self.assertEqual(len(ack[1]), 1)
        self.assertEqual(ack[1][0].text, "查詢中，完成後會再傳送結果。")
        # One carousel (three pages) plus six no-result status texts chunked 5/2.
        self.assertEqual([len(messages) for _, messages in self.line.push_requests], [5, 2])
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers
            )
        )

    async def test_failed_immediate_push_batch_stops_and_keeps_unsent_results(self) -> None:
        airports = tuple(f"AP{index:02d}" for index in range(41))
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            make_offer(destination=airport, total_price=Decimal(str(1000 + index * 100)))
            for index, airport in enumerate(airports)
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(offers),
            self.line,
            self.store,
            clock=lambda: self.now,
        )
        # Forty-one pages split into six carousels; the reply carries the first
        # five messages (forty pages), the sixth message fails to push and its
        # page stays unrecorded.
        self.line.fail_push_request_at = 1
        await service.handle_immediate_query(
            "reply-token", "U-requester", 5
        )
        self.assertEqual(len(self.line.replies), 5)
        self.assertEqual(len(self.line.pushes), 0)
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers[:40]
            )
        )
        self.assertIsNone(self.store.lowest_notified_price(offer_identity(offers[40])))

    async def test_mixed_route_failure_preserves_success_and_records_route_details(self) -> None:
        offer = make_offer()
        provider = FakeFlightProvider()
        provider.route_results = (
            RouteSearchResult("tokyo-5-days", "TPE", "NRT", "ok", (offer,)),
            RouteSearchResult("tokyo-5-days", "TPE", "HND", "error", error_message="boom"),
            RouteSearchResult("tokyo-5-days", "TSA", "NRT", "unsupported"),
            RouteSearchResult("tokyo-5-days", "TSA", "HND", "unsupported"),
            *(
                RouteSearchResult(f"auto-{destination_id}", origin, airport, "ok")
                for destination_id, airport in (
                    ("osaka", "KIX"),
                    ("fukuoka", "FUK"),
                    ("okinawa", "OKA"),
                )
                for origin in ("TPE", "TSA")
            ),
        )
        service = self.service(provider)
        outcome = await service.search(5)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        messages = service.format_outcome_messages(outcome)
        self.assertEqual(len(messages), 4)
        contents = [message_text_content(message) for message in messages]
        self.assertEqual(
            sum("每日價格參考合計" in content for content in contents),
            1,
        )
        self.assertTrue(
            any(
                "每日價格參考合計" in content and "TPE ⇄ HND：來源錯誤" in content
                for content in contents
            ),
            "route failure annotation must ride along inside the region carousel",
        )
        self.assertFalse(any("尚無可用查價來源" in content for content in contents))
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
            RouteSearchResult(monitor_id, origin, destination, "unsupported")
            for monitor_id, airports in (
                ("tokyo-5-days", ("NRT", "HND")),
                ("auto-osaka", ("KIX",)),
                ("auto-fukuoka", ("FUK",)),
                ("auto-okinawa", ("OKA",)),
            )
            for origin in ("TPE", "TSA")
            for destination in airports
        )
        outcome = await self.service(provider).search(5)
        self.assertEqual(outcome.status, "unconfigured")
        texts = tuple(message.text for message in self.service(provider).format_outcome_messages(outcome))
        self.assertEqual(len(texts), 4)
        self.assertTrue(all("尚無可用查價來源" in text for text in texts))
        self.assertIn("東京：尚無可用查價來源", texts[0])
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

    async def test_all_supported_routes_empty_is_no_results_per_location(self) -> None:
        outcome = await self.service(FakeFlightProvider()).search(5)
        self.assertEqual(outcome.status, "no_results")
        texts = tuple(message.text for message in self.service(FakeFlightProvider()).format_outcome_messages(outcome))
        self.assertEqual(
            texts,
            (
                "東京：查無符合條件的機票。",
                "大阪：查無符合條件的機票。",
                "福岡：查無符合條件的機票。",
                "沖繩：查無符合條件的機票。",
            ),
        )


class RegionCarouselCompositionTests(unittest.IsolatedAsyncioTestCase):
    """Direct composition checks for region grouping, ordering and splitting.

    The live search only covers Japan today, so multi-region behavior is
    verified at the composer level with crafted outcomes.
    """

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.settings = multi_region_settings(
            root,
            (
                ("日本", ("NRT", "KIX")),
                ("韓國", ("PUS",)),
            ),
        )
        self.store = NotificationStore(root / "state.sqlite3")
        self.line = FakeLineClient()
        self.service = TravelBotService(
            self.settings,
            FakeFlightProvider(),
            self.line,
            self.store,
            clock=lambda: datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def priced(self, *, destination: str, total: int) -> PricedOffer:
        return make_priced(make_offer(destination=destination, total_price=Decimal(str(total))))

    def compose(self, offers, route_results=()):
        outcome = SearchOutcome(
            status="results", offers=tuple(offers), route_results=tuple(route_results)
        )
        return self.service._compose_region_carousels(
            outcome, tuple(offers), include_status=True
        )

    async def test_each_region_gets_one_carousel_ordered_by_lowest_price(self) -> None:
        offers = (
            self.priced(destination="NRT", total=8000),
            self.priced(destination="KIX", total=5000),
            self.priced(destination="PUS", total=6000),
        )
        result, _, _ = self.compose(offers)
        messages = [message for _, message in sorted(result, key=lambda item: item[0])]
        self.assertEqual(len(messages), 2)
        self.assertIsNotNone(messages[0].flex)
        self.assertIsNotNone(messages[1].flex)
        # Japan's cheapest (NT$5,000) sorts before Korea (NT$6,000).
        self.assertIn("NT$5,000", message_text_content(messages[0]))
        self.assertIn("韓國", message_text_content(messages[1]))

    async def test_region_pages_are_cheapest_first(self) -> None:
        offers = (
            self.priced(destination="NRT", total=8000),
            self.priced(destination="KIX", total=5000),
        )
        result, _, _ = self.compose(offers)
        (message,) = (message for _, message in result)
        pages = message.flex["contents"]
        self.assertIn("NT$5,000", str(pages[0]))
        self.assertIn("NT$8,000", str(pages[1]))

    async def test_no_offer_appears_in_two_messages(self) -> None:
        offers = (
            self.priced(destination="NRT", total=8000),
            self.priced(destination="KIX", total=5000),
            self.priced(destination="PUS", total=6000),
        )
        result, _, _ = self.compose(offers)
        combined = "".join(str(message.flex["contents"]) for _, message in result)
        for priced in offers:
            self.assertEqual(combined.count(priced.offer.booking_url), 1)
        total_pages = sum(len(message.flex["contents"]) for _, message in result)
        self.assertEqual(total_pages, 3)

    async def test_region_failure_annotation_rides_inside_the_region_carousel(self) -> None:
        # One location serving both NRT and KIX (like Tokyo with two airports)
        # plus a Korea location: the KIX route failure rides the region
        # carousel because its location contributed a page, while the Korea
        # failure (no carousel for that region) stays a status text.
        settings = make_settings(Path(self.temp_dir.name), monitors=())
        settings = replace(
            settings,
            destinations={
                "loc0": Destination("loc0", "東京", "日本", ("NRT", "KIX")),
                "loc2": Destination("loc2", "釜山", "韓國", ("PUS",)),
            },
            monitors=(),
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(),
            self.line,
            self.store,
            clock=lambda: datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )
        offers = (self.priced(destination="NRT", total=5000),)
        route_results = (
            RouteSearchResult("m0", "TPE", "NRT", "ok", (offers[0].offer,)),
            RouteSearchResult("m0", "TPE", "KIX", "error", error_message="boom"),
            RouteSearchResult("m1", "TPE", "PUS", "error", error_message="boom"),
        )
        outcome = SearchOutcome(
            status="results", offers=offers, route_results=route_results
        )
        result, status_messages, _ = service._compose_region_carousels(
            outcome, offers, include_status=True
        )
        (message,) = (message for _, message in result)
        bubbles = message.flex["contents"]
        self.assertIn("TPE ⇄ KIX：來源錯誤", str(bubbles[-1]))
        self.assertIn("⚠️ 部分航線未能完成查價", str(bubbles[-1]))
        self.assertNotIn("PUS", str(bubbles[-1]))
        # The Korea location has no carousel, so its failure stays a status text.
        self.assertTrue(
            any("來源錯誤" in message.text for message in status_messages)
        )

    async def test_location_without_pages_reports_its_failure_only_as_status_text(self) -> None:
        # Osaka failed entirely and has no page in the Japan carousel; its
        # failure must surface exactly once, through its own status text —
        # not duplicated inside the region carousel's status bubble.
        offers = (self.priced(destination="NRT", total=5000),)
        route_results = (
            RouteSearchResult("loc0", "TPE", "NRT", "ok", (offers[0].offer,)),
            RouteSearchResult("loc1", "TPE", "KIX", "error", error_message="boom"),
        )
        result, status_messages, _ = self.compose(offers, route_results)
        (message,) = (message for _, message in result)
        pages = message.flex["contents"]
        self.assertEqual(len(pages), 1)
        self.assertNotIn("KIX", str(pages))
        self.assertNotIn("⚠️", str(pages))
        self.assertEqual(len(status_messages), 1)
        self.assertIn("TPE ⇄ KIX：來源錯誤", status_messages[0].text)

    async def test_location_whose_only_page_is_oversized_reports_failure_on_the_bubble(self) -> None:
        # Osaka's only offer exists but its booking link is too long to send,
        # and its route also failed. The failure must surface exactly once —
        # on the region carousel's status bubble, not zero times (the location
        # participated, so the status-text loop skips it). Tokyo's page keeps
        # the region's carousel alive.
        deliverable = self.priced(destination="NRT", total=5000)
        oversized = make_priced(
            make_offer(
                destination="KIX",
                departure_date=date(2027, 1, 12),
                return_date=date(2027, 1, 17),
                total_price=Decimal("4000"),
                booking_url=build_booking_url(
                    "TPE",
                    "KIX",
                    date(2027, 1, 12),
                    date(2027, 1, 17),
                )
                + "#"
                + ("x" * (LINE_MAX_URI_CHARS + 1)),
            )
        )
        settings = make_settings(Path(self.temp_dir.name), monitors=())
        settings = replace(
            settings,
            destinations={
                "tokyo": Destination("tokyo", "東京", "日本", ("NRT",)),
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
            },
            monitors=(),
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(),
            self.line,
            self.store,
            clock=lambda: datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )
        offers = (deliverable, oversized)
        route_results = (
            RouteSearchResult("m0", "TPE", "NRT", "ok", (deliverable.offer,)),
            RouteSearchResult("m1", "TPE", "KIX", "error", error_message="boom"),
        )
        outcome = SearchOutcome(
            status="results", offers=offers, route_results=route_results
        )
        result, status_messages, skipped = service._compose_region_carousels(
            outcome, offers, include_status=True
        )
        self.assertEqual(
            [priced.offer.destination for priced in skipped], ["KIX"]
        )
        (message,) = (message for _, message in result)
        bubbles = message.flex["contents"]
        self.assertEqual(len(bubbles), 2)
        self.assertIn("TPE ⇄ KIX：來源錯誤", str(bubbles[-1]))
        self.assertEqual(status_messages, [])

    async def test_split_region_keeps_its_annotation_on_the_last_carousel(self) -> None:

        airports = tuple(f"JP{index:02d}" for index in range(9))
        settings = multi_region_settings(
            Path(self.temp_dir.name), (("日本", airports), ("韓國", ("PUS",)))
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(),
            self.line,
            self.store,
            clock=lambda: datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )
        offers = tuple(
            make_priced(make_offer(destination=airport, total_price=Decimal(str(6000 + index))))
            for index, airport in enumerate(airports)
        )
        outcome = SearchOutcome(status="results", offers=offers)
        result, _, _ = service._compose_region_carousels(outcome, offers, include_status=False)
        messages = [message for _, message in sorted(result, key=lambda item: item[0])]
        self.assertEqual(len(messages), 2)
        self.assertEqual(len(messages[0].flex["contents"]), 8)
        self.assertEqual(len(messages[1].flex["contents"]), 1)
        combined = "".join(str(message.flex["contents"]) for message in messages)
        for priced in offers:
            self.assertEqual(combined.count(priced.offer.booking_url), 1)



    async def test_carousels_split_to_fit_the_flex_json_limit_before_sending(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO", "SDJ", "MMB")
        settings = locations_settings(Path(self.temp_dir.name), airports)
        offers = tuple(
            make_offer(
                destination=airport,
                total_price=Decimal(str(6000 + index * 100)),
                booking_url=(
                    build_booking_url(
                        "TPE", airport, date(2027, 1, 10), date(2027, 1, 15)
                    )
                    + "#"
                    + ("x" * 9000)
                ),
            )
            for index, airport in enumerate(airports)
        )
        service = TravelBotService(
            settings,
            FakeFlightProvider(offers),
            self.line,
            self.store,
            clock=lambda: datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        )
        now = datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        result = await service.run_daily_search(now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 8)
        messages = [
            message
            for _, batch in self.line.push_requests
            for message in batch
        ]
        # Eight ~9 KB pages cannot share one 50 KB carousel: the compose step
        # must split them into fitting messages instead of letting the LINE
        # client reject the batch (the fake enforces the same limits now).
        self.assertGreaterEqual(len(messages), 2)
        seen_urls: list[str] = []
        for message in messages:
            self.assertIsNotNone(message.flex)
            serialized = json.dumps(message.flex, ensure_ascii=False)
            self.assertLessEqual(
                len(serialized.encode("utf-8")), LINE_MAX_FLEX_JSON_BYTES
            )
            pages = message.flex["contents"]
            self.assertLessEqual(len(pages), CAROUSEL_MAX_PAGES)
            seen_urls.extend(
                page["footer"]["contents"][0]["action"]["uri"] for page in pages
            )
        self.assertEqual(
            sorted(seen_urls),
            sorted(offer.booking_url for offer in offers),
        )
        self.assertTrue(
            all(
                self.store.lowest_notified_price(offer_identity(offer)) is not None
                for offer in offers
            )
        )



class ExceedsMessageLimitTests(unittest.TestCase):
    @staticmethod
    def messages(count: int) -> tuple[OutboundMessage, ...]:
        return tuple(OutboundMessage(f"message-{index}") for index in range(count))

    def test_checkpoint_is_false_up_to_the_limit_and_true_beyond_it(self) -> None:
        self.assertFalse(exceeds_message_limit(self.messages(0)))
        self.assertFalse(exceeds_message_limit(self.messages(4)))
        self.assertFalse(exceeds_message_limit(self.messages(10)))
        self.assertTrue(exceeds_message_limit(self.messages(11)))


if __name__ == "__main__":
    unittest.main()
