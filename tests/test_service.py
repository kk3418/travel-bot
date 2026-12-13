from __future__ import annotations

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
from travelbot.constants import CAROUSEL_MAX_PAGES, LINE_MAX_URI_CHARS
from travelbot.models import OutboundMessage, RouteSearchResult, SearchOutcome
from travelbot.provider import UnconfiguredFlightProvider
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
    TravelBotService,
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
    """Same-destination (NRT) offers with distinct dates and rising prices."""
    start = date(2027, 1, 10)
    return tuple(
        make_offer(
            total_price=Decimal(str(start_price + index * 1000)),
            departure_date=start + timedelta(days=index),
            return_date=start + timedelta(days=index + 5),
        )
        for index in range(count)
    )


def destinations_settings(root: Path, destinations: dict[str, Destination]) -> Settings:
    settings = make_settings(root)
    return replace(settings, destinations=destinations)


def numbered_destinations(airports: tuple[str, ...]) -> dict[str, Destination]:
    return {
        f"loc{index}": Destination(
            id=f"loc{index}",
            name=f"地點{index}",
            region="日本",
            airports=(airport,),
        )
        for index, airport in enumerate(airports)
    }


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

    def pushed_messages(self):
        return [message for _, batch in self.line.push_requests for message in batch]

    async def test_unconfigured_search_is_explicit_and_never_uses_fares(self) -> None:
        service = self.service(UnconfiguredFlightProvider())
        outcome = await service.search()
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
        outcome = await self.service(provider).search(manual=True)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        self.assertEqual(outcome.offers[0].reference_total_twd, 12000)
        self.assertEqual(provider.requests[0].trip_days, self.settings.default_trip_days)
        self.assertEqual(provider.manual_flags, [True])

    async def test_any_price_participates_without_a_cap(self) -> None:
        # AC-1: a total far above the retired 12,000 cap is pushed like any
        # other offer.
        expensive = make_offer(total_price=Decimal("50000"))
        result = await self.service(FakeFlightProvider((expensive,))).run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        content = message_text_content(self.pushed_messages()[0])
        self.assertIn("NT$50,000", content)

    async def test_destination_with_twelve_offers_shows_only_its_cheapest_eight(self) -> None:
        # AC-2: one destination, one carousel, cheapest eight pages in
        # ascending order; the costlier four are not displayed anywhere.
        offers = offer_series(12)
        result = await self.service(FakeFlightProvider(offers)).run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, CAROUSEL_MAX_PAGES)
        pushed = self.pushed_messages()
        self.assertEqual(len(pushed), 1)
        carousel = pushed[0]
        self.assertIsNotNone(carousel.flex)
        pages = carousel.flex["contents"]
        self.assertEqual(len(pages), CAROUSEL_MAX_PAGES)
        page_totals = [
            int(page_str.split("NT$")[1].split(",")[0].replace(",", ""))
            for page_str in (str(page) for page in pages)
        ]
        self.assertNotIn("NT$15,000", message_text_content(carousel))
        self.assertNotIn("NT$16,000", message_text_content(carousel))
        self.assertNotIn("NT$17,000", message_text_content(carousel))
        self.assertEqual(carousel.text, "東京低價機票提醒：8 筆，最低 NT$6,000")

    async def test_each_destination_gets_one_carousel_and_no_offer_is_duplicated(self) -> None:
        # AC-3: every destination's round trips form one message; no offer
        # appears in two messages; messages are sent cheapest first.
        offers = (
            make_offer(destination="NRT", total_price=Decimal("8000")),
            make_offer(
                destination="HND",
                departure_date=date(2027, 1, 11),
                return_date=date(2027, 1, 16),
                total_price=Decimal("5000"),
            ),
            make_offer(destination="KIX", total_price=Decimal("6000")),
        )
        result = await self.service(FakeFlightProvider(offers)).run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 3)
        pushed = self.pushed_messages()
        self.assertEqual(len(pushed), 2)
        tokyo, osaka = pushed
        self.assertEqual(tokyo.text, "東京低價機票提醒：2 筆，最低 NT$5,000")
        self.assertEqual(osaka.text, "大阪低價機票提醒：1 筆，最低 NT$6,000")
        combined = str(tokyo.flex["contents"]) + str(osaka.flex["contents"])
        self.assertIn("HND", str(tokyo.flex["contents"]))
        self.assertIn("KIX", str(osaka.flex["contents"]))
        for offer in offers:
            self.assertEqual(combined.count(offer.booking_url), 1)

    async def test_daily_push_repeats_the_same_offers_every_day(self) -> None:
        # AC-6: notification history is gone; an unchanged offer reappears
        # on the next day's push.
        provider = FakeFlightProvider((make_offer(total_price=Decimal("11000")),))
        service = self.service(provider)
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        second = await service.run_daily_search(self.now.replace(day=10))
        self.assertEqual(second.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)
        self.assertIn("NT$11,000", message_text_content(self.pushed_messages()[1]))

    async def test_immediate_query_resends_the_full_push_content_regardless_of_history(self) -> None:
        # AC-7: after the day's scheduled push already delivered the offer,
        # an immediate query re-delivers the same content.
        provider = FakeFlightProvider((make_offer(total_price=Decimal("7000")),))
        service = self.service(provider)
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "notified")
        self.line.push_requests.clear()
        await service.handle_immediate_query("reply-token", "U-requester")
        self.assertEqual(len(self.line.reply_requests), 1)
        reply_messages = self.line.reply_requests[0][1]
        self.assertEqual(len(reply_messages), 1)
        self.assertIsNotNone(reply_messages[0].flex)
        self.assertIn("NT$7,000", message_text_content(reply_messages[0]))
        self.assertEqual(self.line.push_requests, [])
        # And it can be repeated.
        await service.handle_immediate_query("reply-token-2", "U-requester")
        self.assertEqual(len(self.line.reply_requests), 2)
        self.assertIn("NT$7,000", message_text_content(self.line.reply_requests[1][1][0]))

    async def test_scheduled_search_with_only_unsupported_routes_records_no_matches(self) -> None:
        # A destinations file the configured source covers nowhere is a
        # no-matches day, not a source-configuration problem.
        provider = FakeFlightProvider()
        provider.route_results = tuple(
            RouteSearchResult(destination_id, origin, airport, "unsupported")
            for destination_id, destination in self.settings.destinations.items()
            for origin in self.settings.origin_airports
            for airport in destination.airports
        )
        result = await self.service(provider).run_daily_search(self.now)
        self.assertEqual(result.status, "no_matches")
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.store.schedule_status(self.now.date()), "no_matches")

    async def test_manual_round_pushes_without_claiming_the_daily_slot(self) -> None:
        # A human-triggered round (scheduled=False) delivers the push content
        # but stays off the books: no claim, no schedule_runs record, and the
        # day's scheduled run still fires afterwards.
        provider = FakeFlightProvider((make_offer(total_price=Decimal("7000")),))
        service = self.service(provider)
        manual = await service.run_daily_search(self.now, scheduled=False)
        self.assertEqual(manual.status, "notified")
        self.assertIsNone(self.store.schedule_status(self.now.date()))
        self.assertEqual(len(self.line.pushes), 1)
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "notified")
        self.assertEqual(len(self.line.pushes), 2)
        self.assertEqual(self.store.schedule_status(self.now.date()), "notified")

    async def test_failed_manual_round_stays_off_the_schedule_record(self) -> None:
        provider = FakeFlightProvider((make_offer(),))
        self.line.fail_push_request_at = 1
        result = await self.service(provider).run_daily_search(
            self.now, scheduled=False
        )
        self.assertEqual(result.status, "delivery_error")
        self.assertIsNone(self.store.schedule_status(self.now.date()))

    async def test_manual_round_after_scheduled_run_does_not_overwrite_the_record(self) -> None:
        # The scheduled round already recorded today; a later manual round —
        # failing OR succeeding — must leave that record alone.
        provider = FakeFlightProvider((make_offer(),))
        service = self.service(provider)
        first = await service.run_daily_search(self.now)
        self.assertEqual(first.status, "notified")
        self.line.fail_push_request_at = 2  # the manual round's push request
        manual = await service.run_daily_search(self.now, scheduled=False)
        self.assertEqual(manual.status, "delivery_error")
        self.assertEqual(self.store.schedule_status(self.now.date()), "notified")
        self.line.fail_push_request_at = None
        successful = await service.run_daily_search(self.now, scheduled=False)
        self.assertEqual(successful.status, "notified")
        self.assertEqual(self.store.schedule_status(self.now.date()), "notified")

    async def test_manual_round_counts_as_a_manual_query(self) -> None:
        # A manual round is a human-initiated query: it must go through the
        # provider's manual path (the 3/day quota that also guards the LINE
        # immediate query), so repeated rounds cannot drain the upstream
        # budget the scheduled round depends on.
        provider = FakeFlightProvider((make_offer(),))
        service = self.service(provider)
        await service.run_daily_search(self.now, scheduled=False)
        self.assertEqual(provider.manual_flags, [True])
        await service.run_daily_search(self.now)
        self.assertEqual(provider.manual_flags, [True, False])

    async def test_immediate_query_without_candidates_reports_no_push_content(self) -> None:
        outcome = await self.service(FakeFlightProvider()).search()
        self.assertEqual(outcome.status, "no_results")
        messages = self.service(FakeFlightProvider()).format_outcome_messages(outcome)
        self.assertEqual(
            tuple(message.text for message in messages), (NO_PUSH_CONTENT_MESSAGE,)
        )
        await self.service(FakeFlightProvider()).handle_immediate_query(
            "reply-token", "U-requester"
        )
        self.assertEqual(self.line.replies[0][1].text, NO_PUSH_CONTENT_MESSAGE)

    async def test_immediate_query_with_only_unsupported_routes_reports_no_push_content(self) -> None:
        provider = FakeFlightProvider()
        provider.route_results = tuple(
            RouteSearchResult(destination_id, origin, airport, "unsupported")
            for destination_id, airports in (
                ("tokyo", ("NRT", "HND")),
                ("osaka", ("KIX",)),
                ("fukuoka", ("FUK",)),
                ("okinawa", ("OKA",)),
            )
            for origin in ("TPE", "TSA")
            for airport in airports
        )
        service = self.service(provider)
        outcome = await service.search()
        messages = service.format_outcome_messages(outcome)
        self.assertEqual(
            tuple(message.text for message in messages), (NO_PUSH_CONTENT_MESSAGE,)
        )

    async def test_immediate_query_with_quota_exhaustion_and_errors_reports_their_texts(self) -> None:
        # A single-destination settings so the crafted route results cover
        # every requested route pair.
        settings = destinations_settings(
            Path(self.temp_dir.name),
            {"tokyo": Destination("tokyo", "東京", "日本", ("NRT",))},
        )
        for status, expected in (
            ("quota_exhausted", QUOTA_EXHAUSTED_MESSAGE),
            ("error", GLOBAL_ERROR_MESSAGE),
        ):
            with self.subTest(status=status):
                provider = FakeFlightProvider()
                provider.route_results = tuple(
                    RouteSearchResult("tokyo", origin, "NRT", status, error_message="boom")
                    for origin in ("TPE", "TSA")
                )
                service = TravelBotService(
                    settings, provider, self.line, self.store, clock=lambda: self.now
                )
                outcome = await service.search()
                messages = service.format_outcome_messages(outcome)
                self.assertEqual(
                    tuple(message.text for message in messages), (expected,)
                )

    async def test_scheduled_push_without_candidates_stays_silent(self) -> None:
        result = await self.service(FakeFlightProvider()).run_daily_search(self.now)
        self.assertEqual(result.status, "no_matches")
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.store.schedule_status(self.now.date()), "no_matches")

    async def test_overlong_booking_link_is_the_only_match_stops_the_push(self) -> None:
        offer = make_offer(booking_url=overlong_url())
        result = await self.service(FakeFlightProvider((offer,))).run_daily_search(self.now)
        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(self.line.pushes, [])
        self.assertEqual(self.store.schedule_status(self.now.date()), "message_too_long")

    async def test_oversized_cheaper_offer_lets_the_deliverable_one_through(self) -> None:
        # The undeliverable link is dropped before the eight-page cap, so
        # the page shown is the cheapest deliverable combination; the
        # immediate query appends the skip warning.
        oversized = make_offer(
            departure_date=date(2027, 1, 11),
            return_date=date(2027, 1, 16),
            total_price=Decimal("3000"),
            booking_url=overlong_url(date(2027, 1, 11), date(2027, 1, 16)),
        )
        deliverable = make_offer(total_price=Decimal("7000"))
        provider = FakeFlightProvider((oversized, deliverable))
        result = await self.service(provider).run_daily_search(self.now)
        self.assertEqual(result.status, "notified")
        content = message_text_content(self.pushed_messages()[0])
        self.assertIn("NT$7,000", content)
        self.assertNotIn("2027-01-11", content)
        await self.service(provider).handle_immediate_query("reply-token", "U-requester")
        reply_messages = self.line.reply_requests[0][1]
        contents = [message_text_content(message) for message in reply_messages]
        self.assertTrue(
            any("1 筆每日價格" in content and "已略過" in content for content in contents)
        )

    async def test_immediate_query_with_only_an_oversized_offer_warns(self) -> None:
        oversized = make_offer(total_price=Decimal("3000"), booking_url=overlong_url())
        await self.service(FakeFlightProvider((oversized,))).handle_immediate_query(
            "reply-token", "U-requester"
        )
        reply_messages = self.line.reply_requests[0][1]
        self.assertEqual(len(reply_messages), 1)
        self.assertIn("1 筆每日價格", reply_messages[0].text)
        self.assertIn("已略過", reply_messages[0].text)

    async def test_route_failure_annotation_rides_the_destination_carousel(self) -> None:
        offer = make_offer()
        provider = FakeFlightProvider()
        provider.route_results = (
            RouteSearchResult("tokyo", "TPE", "NRT", "ok", (offer,)),
            RouteSearchResult("tokyo", "TPE", "HND", "error", error_message="boom"),
            RouteSearchResult("tokyo", "TSA", "NRT", "unsupported"),
            RouteSearchResult("tokyo", "TSA", "HND", "unsupported"),
            *(
                RouteSearchResult(destination_id, origin, airport, "ok")
                for destination_id, airport in (
                    ("osaka", "KIX"),
                    ("fukuoka", "FUK"),
                    ("okinawa", "OKA"),
                )
                for origin in ("TPE", "TSA")
            ),
        )
        service = self.service(provider)
        scheduled = await service.run_daily_search(self.now)
        self.assertEqual(scheduled.status, "notified_partial")
        self.assertEqual(len(self.line.pushes), 1)
        content = message_text_content(self.pushed_messages()[0])
        self.assertIn("每日價格參考合計", content)
        self.assertIn("TPE ⇄ HND：來源錯誤", content)
        self.assertIn("⚠️ 部分航線未能完成查價", content)

    async def test_destination_without_any_page_sends_no_message_even_on_failure(self) -> None:
        # A destination with no deliverable offer gets no message — its
        # route failure surfaces nowhere, matching the push-content-only
        # design of the immediate query and the scheduled push.
        tokyo_offer = make_priced(
            make_offer(destination="NRT", total_price=Decimal("5000"))
        )
        offers = (tokyo_offer,)
        provider = FakeFlightProvider()
        provider.route_results = (
            RouteSearchResult("tokyo", "TPE", "NRT", "ok", (tokyo_offer.offer,)),
            RouteSearchResult("tokyo", "TPE", "HND", "error", error_message="boom"),
            RouteSearchResult("osaka", "TPE", "KIX", "error", error_message="boom"),
        )
        service = self.service(provider)
        messages = service.format_push_messages(
            SearchOutcome(status="results", offers=offers, route_results=provider.route_results)
        )
        self.assertEqual(len(messages), 1)
        content = message_text_content(messages[0])
        self.assertIn("TPE ⇄ HND：來源錯誤", content)
        self.assertNotIn("KIX", content)

    async def test_filtering_failure_is_isolated_to_its_route(self) -> None:
        bad = make_offer(destination="NRT")
        object.__setattr__(bad, "outbound_amount", "not-a-decimal")
        good = make_offer(destination="HND")
        outcome = await self.service(FakeFlightProvider((bad, good))).search()
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        by_route = {
            (result.origin, result.destination): result
            for result in outcome.route_results
        }
        self.assertEqual(by_route[("TPE", "NRT")].status, "error")
        self.assertEqual(by_route[("TPE", "HND")].status, "ok")

    async def test_missing_provider_route_is_source_error_not_empty_result(self) -> None:
        provider = FakeFlightProvider()
        provider.route_results = ()
        outcome = await self.service(provider).search()
        self.assertEqual(outcome.status, "error")
        self.assertTrue(
            all(result.error_message == "Provider omitted a requested route." for result in outcome.route_results)
        )
        messages = self.service(provider).format_outcome_messages(outcome)
        self.assertEqual(tuple(message.text for message in messages), (GLOBAL_ERROR_MESSAGE,))

    async def test_fast_query_reply_carries_up_to_five_messages_and_pushes_the_rest(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO")
        settings = destinations_settings(
            Path(self.temp_dir.name), numbered_destinations(airports)
        )
        offers = tuple(
            make_offer(destination=airport, total_price=Decimal(str(1000 + index * 100)))
            for index, airport in enumerate(airports)
        )
        service = TravelBotService(
            settings, FakeFlightProvider(offers), self.line, self.store, clock=lambda: self.now
        )
        await service.handle_immediate_query("reply-token", "U-requester")
        self.assertEqual(
            [len(batch) for _, batch in self.line.reply_requests], [5]
        )
        self.assertEqual([len(batch) for _, batch in self.line.push_requests], [1])
        self.assertEqual(len(self.line.replies), 5)
        self.assertEqual(len(self.line.pushes), 1)

    async def test_failed_immediate_push_batch_stops_the_remainder(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO")
        settings = destinations_settings(
            Path(self.temp_dir.name), numbered_destinations(airports)
        )
        offers = tuple(
            make_offer(destination=airport, total_price=Decimal(str(1000 + index * 100)))
            for index, airport in enumerate(airports)
        )
        service = TravelBotService(
            settings, FakeFlightProvider(offers), self.line, self.store, clock=lambda: self.now
        )
        self.line.fail_push_request_at = 1
        await service.handle_immediate_query("reply-token", "U-requester")
        self.assertEqual(len(self.line.replies), 5)
        self.assertEqual(len(self.line.pushes), 0)

    async def test_failed_scheduled_push_batch_stops_the_remainder(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO")
        settings = destinations_settings(
            Path(self.temp_dir.name), numbered_destinations(airports)
        )
        offers = tuple(
            make_offer(destination=airport, total_price=Decimal(str(6000 + index * 100)))
            for index, airport in enumerate(airports)
        )
        self.line.fail_push_request_at = 1
        result = await TravelBotService(
            settings, FakeFlightProvider(offers), self.line, self.store, clock=lambda: self.now
        ).run_daily_search(self.now)
        self.assertEqual(result.status, "delivery_error")
        self.assertEqual(len(self.line.pushes), 0)

    async def test_slow_query_ack_failure_stops_without_result_push(self) -> None:
        provider = FakeFlightProvider((make_offer(),))
        self.line.fail_reply_request_at = 1
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await self.service(provider).handle_immediate_query("reply-token", "U-requester")
        ack = self.line.reply_requests[0]
        self.assertEqual(ack[0], "reply-token")
        self.assertEqual(len(ack[1]), 1)
        self.assertEqual(ack[1][0].text, "查詢中，完成後會再傳送結果。")
        self.assertEqual(self.line.push_requests, [])

    async def test_slow_query_pushes_all_results_in_batches_after_one_ack(self) -> None:
        airports = ("NRT", "KIX", "FUK", "OKA", "CTS", "NGO")
        settings = destinations_settings(
            Path(self.temp_dir.name), numbered_destinations(airports)
        )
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
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0):
            await service.handle_immediate_query("reply-token", "U-requester")
        ack = self.line.reply_requests[0]
        self.assertEqual(ack[0], "reply-token")
        self.assertEqual(len(ack[1]), 1)
        self.assertEqual(ack[1][0].text, "查詢中，完成後會再傳送結果。")
        # Six destination carousels chunked 5/1 over push.
        self.assertEqual([len(batch) for _, batch in self.line.push_requests], [5, 1])


class DestinationCarouselCompositionTests(unittest.IsolatedAsyncioTestCase):
    """Direct composition checks for destination grouping, ordering and caps."""

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.settings = destinations_settings(
            root,
            {
                "tokyo": Destination("tokyo", "東京", "日本", ("NRT", "HND")),
                "osaka": Destination("osaka", "大阪", "日本", ("KIX",)),
                "busan": Destination("busan", "釜山", "韓國", ("PUS",)),
            },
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

    def priced(self, *, destination: str, total: int) -> OutboundMessage:
        return make_priced(make_offer(destination=destination, total_price=Decimal(str(total))))

    def compose(self, offers, route_results=()):
        outcome = SearchOutcome(
            status="results", offers=tuple(offers), route_results=tuple(route_results)
        )
        return self.service._compose_destination_carousels(outcome)

    async def test_pages_within_a_destination_are_cheapest_first(self) -> None:
        offers = (
            self.priced(destination="NRT", total=8000),
            self.priced(destination="HND", total=5000),
        )
        messages, _ = self.compose(offers)
        self.assertEqual(len(messages), 1)
        pages = messages[0].flex["contents"]
        self.assertIn("NT$5,000", str(pages[0]))
        self.assertIn("NT$8,000", str(pages[1]))

    async def test_messages_are_ordered_by_their_cheapest_page(self) -> None:
        offers = (
            self.priced(destination="NRT", total=8000),
            self.priced(destination="KIX", total=5000),
            self.priced(destination="PUS", total=6000),
        )
        messages, _ = self.compose(offers)
        self.assertEqual(len(messages), 3)
        self.assertIn("NT$5,000", message_text_content(messages[0]))
        self.assertIn("NT$6,000", message_text_content(messages[1]))
        self.assertIn("NT$8,000", message_text_content(messages[2]))

    async def test_unmapped_destination_offers_are_ignored(self) -> None:
        offer = self.priced(destination="XXX", total=5000)
        messages, _ = self.compose((offer,))
        self.assertEqual(messages, [])

    async def test_cap_trims_the_costliest_pages_of_one_destination(self) -> None:
        offers = tuple(self.priced(destination="NRT", total=6000 + index * 100) for index in range(10))
        messages, oversized = self.compose(offers)
        self.assertEqual(len(messages), 1)
        pages = messages[0].flex["contents"]
        self.assertEqual(len(pages), CAROUSEL_MAX_PAGES)
        content = message_text_content(messages[0])
        self.assertIn("NT$6,000", content)
        self.assertNotIn("NT$6,800", content)
        self.assertNotIn("NT$6,900", content)
        self.assertEqual(oversized, [])

    async def test_oversized_links_are_dropped_before_the_cap(self) -> None:
        cheap_oversized = make_priced(
            make_offer(
                destination="NRT",
                departure_date=date(2027, 1, 11),
                return_date=date(2027, 1, 16),
                total_price=Decimal("3000"),
                booking_url=overlong_url(date(2027, 1, 11), date(2027, 1, 16)),
            )
        )
        deliverable = self.priced(destination="HND", total=5000)
        messages, oversized = self.compose((cheap_oversized, deliverable))
        self.assertEqual(len(messages), 1)
        content = message_text_content(messages[0])
        self.assertIn("NT$5,000", content)
        self.assertNotIn("NT$3,000", content)
        self.assertEqual([priced.offer.destination for priced in oversized], ["NRT"])

    async def test_pages_too_big_for_one_carousel_shed_the_costliest_first(self) -> None:
        # Six pages whose booking links are individually legal (just under
        # the 10,000-character uri limit) cannot share one 50 KB carousel;
        # the costliest are shed until the payload fits — nothing is re-batched.
        fat_url = (
            build_booking_url("TPE", "NRT", date(2027, 1, 10), date(2027, 1, 15))
            + "#"
            + ("y" * 9_000)
        )
        start = date(2027, 1, 10)
        offers = tuple(
            make_priced(
                make_offer(
                    destination="NRT",
                    departure_date=start + timedelta(days=index),
                    return_date=start + timedelta(days=index + 5),
                    total_price=Decimal(str(5000 + index * 100)),
                    booking_url=fat_url.replace(
                        f"departureDate={start.isoformat()}",
                        f"departureDate={(start + timedelta(days=index)).isoformat()}",
                    ),
                )
            )
            for index in range(6)
        )
        with self.assertLogs("travelbot.service", level="WARNING"):
            messages, _ = self.compose(offers)
        self.assertEqual(len(messages), 1)
        serialized = json.dumps(messages[0].flex, ensure_ascii=False)
        self.assertLess(len(serialized.encode("utf-8")), 50 * 1024)
        pages = messages[0].flex["contents"]
        self.assertLess(len(pages), len(offers))
        content = message_text_content(messages[0])
        self.assertIn("NT$5,000", content)
        self.assertNotIn("NT$5,500", content)

    async def test_no_offer_appears_in_two_messages(self) -> None:
        offers = (
            self.priced(destination="NRT", total=8000),
            self.priced(destination="HND", total=5000),
            self.priced(destination="KIX", total=6000),
        )
        messages, _ = self.compose(offers)
        combined = "".join(str(message.flex["contents"]) for message in messages)
        for priced in offers:
            self.assertEqual(combined.count(priced.offer.booking_url), 1)
        total_pages = sum(len(message.flex["contents"]) for message in messages)
        self.assertEqual(total_pages, 3)


if __name__ == "__main__":
    unittest.main()
