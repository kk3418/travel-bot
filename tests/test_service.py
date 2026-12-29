from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers import (
    NOW,
    BlockingProvider,
    FakeFlightProvider,
    FakeLineClient,
    FakeTelegramClient,
    expected_line_quick_reply_items,
    render_line_message,
    line_recipient,
    line_router,
    make_criteria,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
    clear_notify_and_today_push_state,
    seed_notify_setting,
)
from travelbot.bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    TELEGRAM_CHANNEL,
    Recipient,
    ReplyTarget,
    TransportRouter,
)
from travelbot.bot.commands import parse_slash_command
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.telegram import message_payloads
from travelbot.bot.texts import (
    LINE_HELP_MESSAGE,
    SUPPORTED_COUNTRY_NAMES,
    SUPPORTED_COUNTRIES_LINE,
)
from travelbot.criteria import SearchValidationError
from travelbot.web_data import AIRPORT_CATALOG
from travelbot.models import (
    SearchCriteria,
    SearchOutcome,
    UserNotifySettings,
    UserSearchSettings,
)
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
    TravelBotService,
)
from travelbot.store import NotificationStore


TAIPEI = ZoneInfo("Asia/Taipei")


def make_inbound_event(
    channel: str,
    user_id: str,
    text: str = "",
    *,
    kind: str = "message",
) -> InboundEvent:
    target_key = user_id if channel == TELEGRAM_CHANNEL else f"reply-{user_id}"
    return InboundEvent(
        recipient=Recipient(channel, user_id),
        target=ReplyTarget(target_key, channel=channel),
        kind=kind,
        text=text,
    )


def make_offers_for(
    count: int,
    *,
    departure_date: date,
    return_date: date,
    start_price: int = 10000,
) -> tuple:
    """Create `count` distinct-price offers all for the same date pair."""
    codes = ("CI", "BR", "JL", "CX", "JX", "IT")
    return tuple(
        make_offer(
            departure_date=departure_date,
            return_date=return_date,
            airline=f"航班 {index:02d}",
            airline_code=codes[index % len(codes)],
            departure_time=time(6 + (index // 6), index % 60),
            arrival_time=time(9 + (index // 6), index % 60),
            total_price_twd=start_price + index,
            booking_url=(
                f"https://www.google.com/travel/flights/search?tfs=offer-{index}"
            ),
        )
        for index in range(count)
    )


class PairOfferProvider:
    """Returns the offers produced by a plan -> offers callable for one pair."""

    configured = True

    def __init__(self, offers_for_plan) -> None:
        self.offers_for_plan = offers_for_plan
        self.plans = []
        self.calls = 0

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.plans.append(criteria)
        self.calls += 1
        return (
            make_date_result(
                criteria.date_start,
                return_date=criteria.date_end,
                offers=self.offers_for_plan(criteria),
            ),
        )


class AirlineFilteringProvider:
    """Filters candidate offers using criteria.airlines, like the real provider."""

    configured = True

    def __init__(self, candidates) -> None:
        self.candidates = candidates
        self.plans = []
        self.calls = 0

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.plans.append(criteria)
        self.calls += 1
        offers = tuple(
            make_offer(
                origin=criteria.origin,
                destination=criteria.destination,
                departure_date=criteria.date_start,
                return_date=criteria.date_end,
                airline=airline,
                airline_code=code,
                total_price_twd=price,
            )
            for code, airline, price in self.candidates
            if not criteria.airlines or code in criteria.airlines
        )
        return (
            make_date_result(
                criteria.date_start,
                return_date=criteria.date_end,
                offers=offers,
            ),
        )


class ServiceTestsBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.store = NotificationStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def make_service(
        self,
        provider: FakeFlightProvider | None = None,
        *,
        line: FakeLineClient | None = None,
        telegram: FakeTelegramClient | None = None,
        date_start: date | None = None,
        date_end: date | None = None,
        line_user_ids: tuple[str, ...] = ("U-allowed",),
        telegram_chat_ids: tuple[str, ...] = (),
        clock: datetime | None = None,
        **settings_overrides,
    ) -> tuple[TravelBotService, FakeFlightProvider, FakeLineClient]:
        settings = make_settings(self.root, **settings_overrides)
        provider = provider or FakeFlightProvider()
        line = line or FakeLineClient()
        for user_id in line_user_ids:
            self.store.register_recipient(LINE_CHANNEL, user_id, NOW)
        for chat_id in telegram_chat_ids:
            self.store.register_recipient(TELEGRAM_CHANNEL, chat_id, NOW)
        transports = {LINE_CHANNEL: line}
        if telegram is not None:
            transports[TELEGRAM_CHANNEL] = telegram
        service = TravelBotService(
            settings,
            provider,
            TransportRouter(transports),
            self.store,
            clock=(lambda: clock) if clock is not None else (lambda: NOW),
        )
        self.search_criteria: SearchCriteria | None = None
        if date_start is not None or date_end is not None:
            start = date_start or date(2027, 2, 8)
            end = date_end or start
            self.search_criteria = SearchCriteria(
                origin=settings.origin,
                destination=settings.destination,
                date_start=start,
                date_end=end,
                airlines=(),
            )
            for user_id in (
                "U-allowed",
                "U-a",
                "U-b",
                "U-c",
                "user-id",
            ):
                self.store.save_user_search_settings(
                    line_recipient(user_id).key,
                    UserSearchSettings(date_start=start, date_end=end),
                    NOW,
                )
        return service, provider, line

    async def send_slash(
        self,
        service: TravelBotService,
        reply_token: str,
        user_id: str,
        text: str,
    ) -> None:
        command = parse_slash_command(text)
        assert command is not None
        target = ReplyTarget(reply_token)
        recipient = line_recipient(user_id)
        if command.action == "result":
            await service.handle_immediate_query(target, recipient)
        else:
            await service.handle_help_command(target, recipient, command)

    def seed_notify(
        self,
        *keys: str,
        daily_time: str = "09:00",
        start_date: date | None = None,
        now: datetime | None = None,
        result_limit: int | None = None,
    ) -> None:
        seed_now = now or NOW
        seed_start = start_date or seed_now.date()
        for key in keys:
            seed_notify_setting(
                self.store,
                key,
                daily_time,
                seed_start,
                seed_now,
                result_limit=result_limit,
            )

    async def drain_background_tasks(
        self, service: TravelBotService
    ) -> None:
        while service._background_tasks:
            await asyncio.gather(
                *tuple(service._background_tasks),
                return_exceptions=True,
            )

    def search_event_count(self) -> int:
        return int(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM search_events"
            ).fetchone()[0]
        )

    async def send_command(
        self,
        service: TravelBotService,
        client: FakeLineClient | FakeTelegramClient,
        channel: str,
        user_id: str,
        text: str,
    ) -> str:
        before = len(client.reply_requests)
        await service.handle_inbound(
            make_inbound_event(channel, user_id, text)
        )
        self.assertEqual(
            len(client.reply_requests),
            before + 1,
            f"expected one reply for {text!r}",
        )
        message = client.reply_requests[-1][1][0]
        self.assertIsInstance(message, StatusMessage)
        return message.text


class CountingProvider:
    configured = True

    def __init__(self, results: tuple) -> None:
        self.results = results
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.calls == 1:
                self.first_started.set()
                await self.release_first.wait()
            return self.results
        finally:
            self.active -= 1


class FailOnceProvider:
    """Fails the first search after the test releases it, then succeeds."""

    configured = True

    def __init__(self, results: tuple) -> None:
        self.results = results
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.calls == 1:
                self.first_started.set()
                await self.release_first.wait()
                raise RuntimeError("blocked")
            return self.results
        finally:
            self.active -= 1


class SearchTests(ServiceTestsBase):
    async def test_search_builds_single_route_plan_and_returns_cheapest(self) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 14)
        results = (
            make_date_result(
                departure,
                return_date=return_date,
                offers=(
                    make_offer(
                        departure_date=departure,
                        return_date=return_date,
                        total_price_twd=18000,
                    ),
                    make_offer(
                        departure_date=departure,
                        return_date=return_date,
                        total_price_twd=16000,
                    ),
                ),
            ),
            # A result outside the requested date pair must be ignored.
            make_date_result(
                date(2027, 2, 9),
                return_date=date(2027, 2, 15),
                offers=(
                    make_offer(
                        departure_date=date(2027, 2, 9),
                        return_date=date(2027, 2, 15),
                        total_price_twd=15000,
                    ),
                ),
            ),
        )
        provider = FakeFlightProvider(results)
        service, provider, _ = self.make_service(
            provider,
            date_start=departure,
            date_end=return_date,
        )
        outcome = await service.search(criteria=self.search_criteria)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(
            [offer.total_price_twd for offer in outcome.offers], [16000, 18000]
        )
        self.assertEqual(len(provider.plans), 1)
        plan = provider.plans[0]
        self.assertEqual(plan.origin, "TPE")
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.date_start, departure)
        self.assertEqual(plan.date_end, return_date)
        self.assertFalse(hasattr(plan, "trip_days"))
        self.assertEqual(
            plan.airlines, ()
        )

    async def test_omitted_requested_date_becomes_error_and_other_dates_ignored(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 9),
                    offers=(
                        make_offer(
                            departure_date=date(2027, 2, 9),
                            return_date=date(2027, 2, 14),
                        ),
                    ),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        outcome = await service.search(criteria=self.search_criteria)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(outcome.offers, ())
        self.assertEqual(outcome.failed_dates, (date(2027, 2, 8),))

    async def test_shared_search_limit_counts_uncached_searches(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=3,
        )
        for _ in range(3):
            service._cache.clear()
            outcome = await service.search(manual=True, criteria=self.search_criteria)
            self.assertEqual(outcome.status, "results")
        service._cache.clear()
        exhausted = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(exhausted.status, "quota_exhausted")
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(self.store.search_count(NOW.date()), 3)

    async def test_scheduled_and_manual_share_cache_and_quota(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=1,
        )
        self.seed_notify("line:U-allowed")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(len(provider.plans), 1)
        manual = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(manual.status, "results")
        self.assertEqual(len(provider.plans), 1)
        service._cache.clear()
        exhausted = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(exhausted.status, "quota_exhausted")
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_manual_search_populates_cache_used_by_scheduled_run(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        manual = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(manual.status, "results")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(len(line.push_requests), 1)

    async def test_cache_returns_identical_messages_without_provider_or_quota(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
                make_date_result(
                    date(2027, 2, 9),
                    status="error",
                    error_message="blocked",
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "results")
        self.assertEqual(first.failed_dates, ())
        first_messages = service.format_outcome_messages(LINE_CHANNEL, first)
        second = await service.search(manual=True, criteria=self.search_criteria)
        self.assertIs(second, first)
        second_messages = service.format_outcome_messages(LINE_CHANNEL, second)
        self.assertEqual(
            first_messages,
            second_messages,
        )
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_no_results_are_not_cached(self) -> None:
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), status="no_results"),)
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "no_results")
        provider.results = (
            make_date_result(
                date(2027, 2, 8),
                offers=(make_offer(),),
            ),
        )
        second = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(second.status, "results")
        third = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(third.status, "results")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(provider.max_stops_calls, [None, None])
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_provider_error_is_not_cached(self) -> None:
        provider = FakeFlightProvider(error=RuntimeError("blocked"))
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "error")
        provider.error = None
        provider.results = (
            make_date_result(
                date(2027, 2, 8),
                offers=(make_offer(),),
            ),
        )
        second = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(second.status, "results")
        third = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(third.status, "results")
        self.assertEqual(len(provider.plans), 2)

    async def test_cache_expires_on_next_local_day(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "results")
        service._clock = lambda: datetime(
            2026, 12, 15, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        second = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(second.status, "results")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(date(2026, 12, 15)), 1)

    async def test_search_rechecks_date_after_waiting_for_lock(self) -> None:
        provider = BlockingProvider(
            lambda criteria: (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            ),
            block_on_call=None,
        )
        service, _, _ = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        clock = [
            datetime(2026, 12, 14, 23, 59, 50, tzinfo=ZoneInfo("Asia/Taipei"))
        ]
        service._clock = lambda: clock[0]
        first = asyncio.create_task(service.search(manual=True, criteria=self.search_criteria))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        second = asyncio.create_task(service.search(manual=True, criteria=self.search_criteria))
        for _ in range(10):
            # Wait until the second request is actually queued on the search
            # lock while the clock is still on day 1.
            if service._search_lock._waiters:
                break
            await asyncio.sleep(0)
        self.assertTrue(service._search_lock._waiters)
        clock[0] = datetime(
            2026, 12, 15, 0, 0, 10, tzinfo=ZoneInfo("Asia/Taipei")
        )
        provider.release.set()
        first_outcome, second_outcome = await asyncio.gather(first, second)
        self.assertEqual(first_outcome.status, "results")
        self.assertEqual(second_outcome.status, "results")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(
            self.store.search_count(date(2026, 12, 14)), 1
        )
        self.assertEqual(
            self.store.search_count(date(2026, 12, 15)), 1
        )

    async def test_cache_is_not_shared_across_service_instances(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        first_service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = await first_service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "results")
        second_service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        second = await second_service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(second.status, "results")
        self.assertEqual(len(provider.plans), 2)

    async def test_cache_hit_is_served_after_quota_exhausted(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=1,
        )
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "results")
        second = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(second.status, "results")
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_scheduled_run_without_cache_and_no_quota_skips_provider(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=1,
        )
        self.seed_notify("line:U-allowed")
        self.assertEqual(
            self.store.claim_search(NOW.date(), NOW, daily_limit=1), "claimed"
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "quota_exhausted")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "quota_exhausted",
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])

    async def test_scheduled_run_with_cache_serves_it_after_quota_exhausted(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=1,
        )
        self.seed_notify("line:U-allowed")
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "results")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "notified",
        )
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_concurrent_searches_are_serialized(self) -> None:
        provider = CountingProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, _ = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = asyncio.create_task(service.search(criteria=self.search_criteria))
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        second = asyncio.create_task(service.search(criteria=self.search_criteria))
        await asyncio.sleep(0)
        self.assertEqual(provider.active, 1)
        self.assertEqual(provider.max_active, 1)
        provider.release_first.set()
        first_outcome, second_outcome = await asyncio.gather(first, second)
        self.assertEqual(first_outcome.status, "results")
        self.assertIs(second_outcome, first_outcome)
        self.assertEqual(provider.max_active, 1)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_concurrent_failed_first_search_retries_serially(self) -> None:
        provider = FailOnceProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, _ = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = asyncio.create_task(service.search(criteria=self.search_criteria))
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        second = asyncio.create_task(service.search(criteria=self.search_criteria))
        await asyncio.sleep(0)
        self.assertEqual(provider.active, 1)
        provider.release_first.set()
        first_outcome, second_outcome = await asyncio.gather(first, second)
        self.assertEqual(first_outcome.status, "error")
        self.assertEqual(second_outcome.status, "results")
        self.assertEqual(provider.max_active, 1)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_past_criteria_is_rejected_without_calling_provider(self) -> None:
        provider = FakeFlightProvider()
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        service._clock = lambda: datetime(
            2027, 3, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        with self.assertRaises(SearchValidationError) as raised:
            await service.search(criteria=self.search_criteria)
        self.assertEqual(raised.exception.field, "date_start")
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2027, 3, 1)), 0)


class RegistrationAndRateLimitTests(ServiceTestsBase):
    async def test_AC5_service_imports_legacy_once_and_env_does_not_gate(
        self,
    ) -> None:
        service, _, _ = self.make_service(
            line_user_ids=(),
            legacy_line_user_ids=("U-a", "U-b"),
            legacy_telegram_chat_ids=("123",),
        )
        self.assertEqual(
            self.store.list_recipients(),
            (
                ("line", "U-a"),
                ("line", "U-b"),
                ("telegram", "123"),
            ),
        )
        other_settings = make_settings(
            self.root,
            legacy_line_user_ids=("U-late",),
            legacy_telegram_chat_ids=("999",),
        )
        other_service = TravelBotService(
            other_settings,
            FakeFlightProvider(),
            line_router(FakeLineClient()),
            self.store,
            clock=lambda: NOW,
        )
        self.assertEqual(
            self.store.list_recipients(),
            (
                ("line", "U-a"),
                ("line", "U-b"),
                ("telegram", "123"),
            ),
        )
        # Legacy env values never gate which users can interact.
        await other_service.handle_inbound(
            InboundEvent(
                recipient=line_recipient("U-new"),
                target=ReplyTarget("r-new", user_id="U-new"),
                kind="message",
                text="/help",
            )
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-new"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.list_recipients()[-1], ("line", "U-new")
        )
        # Keep the first service variable used so lint isn't unhappy.
        self.assertIsNotNone(service)

    async def test_AC3_inbound_registration_order_and_restart_persistence(
        self,
    ) -> None:
        path = self.root / "state.sqlite3"
        settings = make_settings(self.root)
        store = NotificationStore(path)
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        try:
            service = TravelBotService(
                settings,
                FakeFlightProvider(),
                TransportRouter(
                    {LINE_CHANNEL: line, TELEGRAM_CHANNEL: telegram}
                ),
                store,
                clock=lambda: NOW,
            )
            events = (
                InboundEvent(
                    recipient=Recipient(LINE_CHANNEL, "U-a"),
                    target=ReplyTarget("r1"),
                    kind="welcome",
                ),
                InboundEvent(
                    recipient=Recipient(LINE_CHANNEL, "U-b"),
                    target=ReplyTarget("r2"),
                    kind="message",
                    text="/unrelated",
                ),
                InboundEvent(
                    recipient=Recipient(TELEGRAM_CHANNEL, "123"),
                    target=ReplyTarget("123", channel=TELEGRAM_CHANNEL),
                    kind="welcome",
                ),
                InboundEvent(
                    recipient=Recipient(TELEGRAM_CHANNEL, "456"),
                    target=ReplyTarget("456", channel=TELEGRAM_CHANNEL),
                    kind="message",
                    text="hello",
                ),
            )
            for event in events:
                await service.handle_inbound(event)
            await service.handle_inbound(events[1])
            expected = (
                ("line", "U-a"),
                ("line", "U-b"),
                ("telegram", "123"),
                ("telegram", "456"),
            )
            self.assertEqual(store.list_recipients(), expected)
        finally:
            store.close()

        reopened = NotificationStore(path)
        try:
            self.assertEqual(reopened.list_recipients(), expected)
            restarted = TravelBotService(
                settings,
                FakeFlightProvider(),
                TransportRouter({LINE_CHANNEL: FakeLineClient()}),
                reopened,
                clock=lambda: NOW,
            )
            self.assertEqual(
                [
                    f"{channel}:{user_id}"
                    for channel, user_id in restarted.store.list_recipients()
                ],
                [
                    "line:U-a",
                    "line:U-b",
                    "telegram:123",
                    "telegram:456",
                ],
            )
        finally:
            reopened.close()

    async def test_AC4_unfollow_keeps_settings_and_refollow_appends(self) -> None:
        service, _, line = self.make_service(
            line_user_ids=("U-b",),
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.store.save_user_search_settings(
            "line:U-a", UserSearchSettings(destination="KIX"), NOW
        )
        await service.handle_inbound(
            InboundEvent(
                recipient=line_recipient("U-a"),
                target=None,
                kind="unfollow",
            )
        )
        self.assertEqual(line.reply_requests, [])
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "KIX"
        )

        await service.handle_inbound(
            InboundEvent(
                recipient=line_recipient("U-a"),
                target=ReplyTarget("r-follow", user_id="U-a"),
                kind="welcome",
            )
        )
        self.assertEqual(
            self.store.list_recipients(),
            (("line", "U-b"), ("line", "U-a")),
        )
        self.assertIn("歡迎", line.reply_requests[-1][1][0].text)

    async def test_ADD3_follow_without_target_registers_without_welcome(
        self,
    ) -> None:
        service, _, line = self.make_service(line_user_ids=())
        await service.handle_inbound(
            InboundEvent(
                recipient=line_recipient("U-new"),
                target=None,
                kind="welcome",
            )
        )
        self.assertEqual(line.reply_requests, [])
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-new"),)
        )

    async def test_AC8_global_chat_rate_limit_direct_reply_cache_and_commands(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8), offers=(make_offer(),)
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=(),
            rate_limit_max_queries=2,
            rate_limit_window_minutes=60,
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="NRT",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
            NOW,
        )
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-b")
        )
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 2)
        pushes_before = len(line.push_requests)
        replies_before = len(line.reply_requests)

        await service.handle_immediate_query(
            ReplyTarget("q3"), line_recipient("U-c")
        )
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, RATE_LIMITED_MESSAGE
        )
        self.assertEqual(len(line.push_requests), pushes_before)
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 2)

        # A matching cache hit is still answered directly while rate-limited.
        replies_before = len(line.reply_requests)
        await service.handle_immediate_query(
            ReplyTarget("q4"), line_recipient("U-a")
        )
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        self.assertIsInstance(line.reply_requests[-1][1][0], CarouselMessage)
        self.assertEqual(len(line.push_requests), pushes_before)
        self.assertEqual(len(provider.plans), 2)

        # Non-search commands such as /help are not rate-limited.
        replies_before = len(line.reply_requests)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-c", "/help")
        )
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        self.assertIn(
            "/line/settings#token=",
            line.reply_requests[-1][1][0].line_help_uri,
        )
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_AC8_quota_exhausted_takes_precedence_over_rate_limit(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8), offers=(make_offer(),)
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=(),
            daily_search_limit=2,
            rate_limit_max_queries=2,
            rate_limit_window_minutes=60,
        )
        first = await service.search(
            manual=True,
            criteria=make_criteria(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
        )
        second = await service.search(
            manual=True,
            criteria=make_criteria(
                destination="NRT",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
        )
        self.assertEqual(first.status, "results")
        self.assertEqual(second.status, "results")
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 2)
        await service.handle_immediate_query(
            ReplyTarget("q-quota"), line_recipient("U-c")
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUOTA_EXHAUSTED_MESSAGE
        )
        self.assertEqual(line.push_requests, [])
        self.assertEqual(len(provider.plans), 2)

    async def test_AC8_race_stolen_after_prechecks_pushes_rate_limited(
        self,
    ) -> None:
        provider = FailOnceProvider(
            (
                make_date_result(
                    date(2027, 2, 8), offers=(make_offer(),)
                ),
            )
        )
        line = FirstReplyBlockingLineClient()
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line=line,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=(),
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        first = asyncio.create_task(
            service.handle_immediate_query(
                ReplyTarget("r1"), line_recipient("U-a")
            )
        )
        await asyncio.wait_for(line.first_reply_started.wait(), timeout=1)
        second = asyncio.create_task(
            service.handle_immediate_query(
                ReplyTarget("r2"), line_recipient("U-a")
            )
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        line.release_first_reply.set()
        for _ in range(20):
            if len(line.reply_requests) >= 2:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(line.reply_requests), 2)
        self.assertEqual(
            [request[1][0].text for request in line.reply_requests],
            [QUERY_IN_PROGRESS_MESSAGE, QUERY_IN_PROGRESS_MESSAGE],
        )
        provider.release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            {messages[0].text for _, messages in line.push_requests},
            {GLOBAL_ERROR_MESSAGE, RATE_LIMITED_MESSAGE},
        )

    async def test_AC7_concurrent_manual_searches_never_exceed_rate_limit(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8), offers=(make_offer(),)
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            line_user_ids=(),
            daily_search_limit=10,
            rate_limit_max_queries=2,
            rate_limit_window_minutes=60,
        )
        destinations = ("KIX", "NRT", "SIN", "BKK", "HKG")
        outcomes = await asyncio.gather(
            *(
                service.search(
                    manual=True,
                    criteria=make_criteria(
                        destination=destination,
                        date_start=date(2027, 2, 8),
                        date_end=date(2027, 2, 13),
                    ),
                )
                for destination in destinations
            )
        )
        statuses = [outcome.status for outcome in outcomes]
        self.assertEqual(statuses.count("results"), 2)
        self.assertEqual(statuses.count("rate_limited"), 3)
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 2)

    async def test_AC10_daily_push_counts_but_ignores_short_rate_limit(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8), offers=(make_offer(),)
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=("U-a", "U-b", "U-c"),
            daily_search_limit=10,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        self.seed_notify("line:U-a", "line:U-b")
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="NRT",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
            NOW,
        )
        # Consume the short-window rate limit with a manual search whose
        # criteria differ from both due users' criteria.
        first = await service.search(
            manual=True,
            criteria=make_criteria(
                destination="BKK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
        )
        self.assertEqual(first.status, "results")
        self.assertEqual(self.store.recent_search_count(NOW, 60), 1)

        scheduled = await service.run_daily_search(NOW)
        self.assertEqual(scheduled.status, "notified")
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(self.store.search_count(NOW.date()), 3)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 3)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "notified",
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-c", NOW.date())
        )

        # A second same-day run (scheduled=False) is still at-most-once.
        second = await service.run_daily_search(NOW, scheduled=False)
        self.assertEqual(second.status, "no_due_users")
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(self.store.search_count(NOW.date()), 3)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )


class FormattingTests(ServiceTestsBase):
    async def test_results_produce_one_carousel_with_outbound_details(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        outcome = await service.search(criteria=self.search_criteria)
        messages = service.format_push_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(messages[0].offers), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        content = message_text_content(messages[0])
        self.assertIn("TPE ⇄ FUK｜台灣虎航", content)
        self.assertIn("去程 2027-02-08｜08:30–12:00", content)
        self.assertIn("回程 2027-02-13", content)
        self.assertIn("來回總價 NT$16,780", content)
        self.assertIn("查看 Google Flights", content)
        self.assertNotIn("去程 NT$", content)
        self.assertNotIn("回程 NT$", content)

    async def test_partial_failure_is_silent_on_line_and_telegram(self) -> None:
        telegram = FakeTelegramClient()
        service, _, _ = self.make_service(
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            telegram=telegram,
        )
        outcome = SearchOutcome(
            status="results",
            offers=(make_offer(),),
            failed_dates=(date(2027, 2, 9),),
        )
        line_messages = service.format_outcome_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(line_messages), 1)
        self.assertIsInstance(line_messages[0], CarouselMessage)
        self.assertEqual(line_messages[0].failed_dates, (date(2027, 2, 9),))
        line_content = message_text_content(line_messages[0])
        self.assertNotIn("部分日期查價失敗", line_content)
        self.assertNotIn("查價失敗", line_content)
        self.assertNotIn("⚠️", line_content)
        self.assertEqual(
            service.format_push_messages(LINE_CHANNEL, outcome),
            (line_messages[0],),
        )

        telegram_messages = service.format_outcome_messages(
            TELEGRAM_CHANNEL, outcome
        )
        self.assertEqual(len(telegram_messages), 1)
        self.assertIsInstance(telegram_messages[0], CarouselMessage)
        payloads = message_payloads(telegram_messages)
        self.assertEqual(len(payloads), 1)
        telegram_text = str(payloads[0]["text"])
        self.assertNotIn("部分日期查價失敗", telegram_text)
        self.assertNotIn("查價失敗", telegram_text)
        self.assertNotIn("⚠️", telegram_text)

    async def test_all_offers_with_oversized_urls_report_dropped_count(self) -> None:
        service, _, _ = self.make_service()
        outcome = SearchOutcome(
            status="results",
            offers=(
                make_offer(booking_url="https://example.com/" + "x" * 10001),
                make_offer(
                    departure_date=date(2027, 2, 9),
                    booking_url="https://example.com/" + "y" * 10001,
                ),
            ),
        )
        messages = service.format_outcome_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(messages), 1)
        self.assertIn("2 筆機票", messages[0].text)

    async def test_oversized_url_is_skipped_and_later_offers_fill_carousel(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        offers = tuple(
            make_offer(
                departure_date=departure,
                return_date=return_date,
                total_price_twd=10000 + offset,
                booking_url=(
                    "https://example.com/" + "x" * 10001
                    if offset == 0
                    else "https://www.google.com/travel/flights/search?tfs=ok"
                ),
            )
            for offset in range(6)
        )
        provider = FakeFlightProvider(
            (
                make_date_result(
                    departure,
                    return_date=return_date,
                    offers=offers,
                ),
            )
        )
        service, _, _ = self.make_service(
            provider,
            date_start=departure,
            date_end=return_date,
        )
        outcome = await service.search(criteria=self.search_criteria)
        messages = service.format_push_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(messages[0].offers), 5)
        self.assertEqual(
            [offer.total_price_twd for offer in messages[0].offers],
            [10001, 10002, 10003, 10004, 10005],
        )
        self.assertEqual(
            {offer.departure_date for offer in messages[0].offers},
            {departure},
        )

    async def test_status_messages(self) -> None:
        service, _, _ = self.make_service()
        cases = (
            (SearchOutcome(status="unconfigured"), SOURCE_UNCONFIGURED_MESSAGE),
            (SearchOutcome(status="error"), GLOBAL_ERROR_MESSAGE),
            (SearchOutcome(status="no_results"), NO_PUSH_CONTENT_MESSAGE),
            (SearchOutcome(status="quota_exhausted"), QUOTA_EXHAUSTED_MESSAGE),
        )
        for outcome, expected in cases:
            with self.subTest(status=outcome.status):
                messages = service.format_outcome_messages(LINE_CHANNEL, outcome)
                self.assertEqual(messages[0].text, expected)


class SlowFakeFlightProvider:
    """Returns after the test releases it; used to force the ACK slow path."""

    configured = True

    def __init__(self, results: tuple) -> None:
        self.results = results
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.started.set()
        await self.release.wait()
        return self.results


class DailyRunTests(ServiceTestsBase):
    async def test_scheduled_run_claims_once_and_pushes(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 1)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "notified",
        )
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)

    async def test_provider_error_is_recorded_and_not_retried_same_day(self) -> None:
        provider = FakeFlightProvider(error=RuntimeError("blocked"))
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "provider_error")
        self.assertEqual(line.push_requests, [])
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "provider_error",
        )
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "no_due_users")

    async def test_no_due_users_skips_before_search_and_claim(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=(),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(self.store.get_daily_push_state("line:U-a", NOW.date()))

    async def test_unconfigured_provider_skips_before_search_without_claim(
        self,
    ) -> None:
        provider = FakeFlightProvider(configured=False)
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "source_unconfigured")
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-allowed", NOW.date())
        )

    async def test_AC7_immediate_query_acks_by_reply_then_pushes_result(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        await service.handle_immediate_query(ReplyTarget("reply-token"), line_recipient("user-id"))
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(line.reply_requests[0][0], "reply-token")
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(line.push_requests[0][0], "user-id")
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(line.push_requests[0][1][0])
        )

    async def test_AC8_second_immediate_query_replies_from_cache_without_ack(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        await service.handle_immediate_query(ReplyTarget("reply-1"), line_recipient("U-a"))
        await service.handle_immediate_query(ReplyTarget("reply-2"), line_recipient("U-b"))
        self.assertEqual(len(line.reply_requests), 2)
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertIsInstance(line.reply_requests[1][1][0], CarouselMessage)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        first = line.push_requests[0][1][0]
        second = line.reply_requests[1][1][0]
        self.assertEqual(first, second)

    async def test_immediate_query_quota_exhausted_replies_without_calling_provider(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=3,
        )
        for _ in range(3):
            service._cache.clear()
            await service.search(manual=True, criteria=self.search_criteria)
        service._cache.clear()
        await service.handle_immediate_query(ReplyTarget("reply-token"), line_recipient("user-id"))
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUOTA_EXHAUSTED_MESSAGE
        )
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(self.store.search_count(NOW.date()), 3)

    async def test_daily_push_sends_same_carousel_to_each_registered_user(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=("U-a", "U-b", "U-c"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a", "U-b"]
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-c", NOW.date())
        )
        first_messages = line.push_requests[0][1]
        second_messages = line.push_requests[1][1]
        self.assertEqual(
            first_messages,
            second_messages,
        )

    async def test_partial_push_failure_marks_notified_partial_and_continues(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        line.fail_push_request_at = 1
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "delivery_error",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "notified",
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a", "U-b"]
        )
        self.assertEqual(
            [recipient for recipient, _ in line.pushes], ["U-b"]
        )
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 2)

    async def test_individual_push_failure_logs_warning_not_error(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        line.fail_push_request_at = 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "delivery_error")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "delivery_error",
        )
        self.assertTrue(
            any(
                record.levelname == "WARNING"
                and "push failed" in record.getMessage()
                for record in logs.records
            )
        )
        self.assertFalse(
            any(record.levelname == "ERROR" for record in logs.records)
        )

    async def test_scheduled_all_failed_dates_does_not_push(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    status="error",
                    error_message="blocked",
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "provider_error")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "provider_error",
        )
        self.assertEqual(line.push_requests, [])

    async def test_all_push_failures_mark_delivery_error(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        line.fail_all_push_requests = True
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "delivery_error")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "delivery_error",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "delivery_error",
        )
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(line.pushes, [])

    async def test_AC3_follow_welcome_includes_supported_countries(self) -> None:
        expected_names: list[str] = []
        for airport in AIRPORT_CATALOG:
            if airport["country"] not in expected_names:
                expected_names.append(airport["country"])
        self.assertEqual(SUPPORTED_COUNTRY_NAMES, tuple(expected_names))
        expected_line = (
            "支援的國家／地區：日本、韓國、香港、澳門、中國、泰國、越南、"
            "新加坡、義大利、德國、法國、奧地利、捷克、英國、澳洲、美國"
        )
        self.assertEqual(SUPPORTED_COUNTRIES_LINE, expected_line)
        self.assertNotIn("台灣", SUPPORTED_COUNTRIES_LINE)
        self.assertNotIn("支援的國家／地區", LINE_HELP_MESSAGE)

        service, provider, line = self.make_service(
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        await service.handle_follow(ReplyTarget("follow-reply"))
        text = line.reply_requests[0][1][0].text
        self.assertIn(SUPPORTED_COUNTRIES_LINE, text)
        self.assertIn("歡迎使用機票提醒 bot！", text)
        self.assertIn("目前航線：TPE ⇄ FUK", text)
        self.assertIn("可用方式：", text)
        self.assertIn("/result", text)
        self.assertIn("/help", text)
        self.assertIn("立即查詢", text)
        self.assertIn("設定", text)
        self.assertEqual(provider.plans, [])

    async def test_follow_welcome_replies_with_current_route(self) -> None:
        service, provider, line = self.make_service(
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        await service.handle_follow(ReplyTarget("follow-reply"))
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(line.reply_requests[0][0], "follow-reply")
        text = line.reply_requests[0][1][0].text
        self.assertIn("歡迎", text)
        self.assertIn("TPE ⇄ FUK", text)
        self.assertIn("/result", text)
        self.assertNotIn("/query", text)
        self.assertEqual(provider.plans, [])

    async def test_follow_welcome_uses_line_recipient_saved_destination(
        self,
    ) -> None:
        service, provider, line = self.make_service(
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.store.save_user_search_settings(
            "line:U-follow",
            UserSearchSettings(destination="KIX"),
            NOW,
        )
        await service.handle_follow(
            ReplyTarget("follow-reply", user_id="U-follow"),
            Recipient(LINE_CHANNEL, "U-follow"),
        )
        self.assertEqual(len(line.reply_requests), 1)
        text = line.reply_requests[0][1][0].text
        self.assertIn("目前航線：TPE ⇄ KIX", text)
        self.assertNotIn("TPE ⇄ FUK", text)
        self.assertIn("/result", text)
        self.assertIn("/help", text)
        self.assertEqual(provider.plans, [])
        # Reading the welcome route must not persist normalized settings.
        self.assertEqual(
            self.store.get_user_search_settings("line:U-follow").destination,
            "KIX",
        )

    async def test_follow_welcome_failure_is_logged_not_raised(self) -> None:
        line = FakeLineClient()
        line.fail_reply_request_at = 1
        service, _, _ = self.make_service(line=line)
        with self.assertLogs("travelbot.service", level="WARNING"):
            await service.handle_follow(ReplyTarget("follow-reply"))

    async def test_cancelled_before_push_clears_claim_and_can_retry_same_day(
        self,
    ) -> None:
        provider = SlowFakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        task = asyncio.create_task(service.run_daily_search(NOW))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        # Cancelled before any push attempt: the claim is cleared so a later
        # run or changed time the same day can still deliver.
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-allowed", NOW.date())
        )
        provider.release.set()
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "notified",
        )
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)

    async def test_cancel_after_store_close_does_not_mask_cancellation(self) -> None:
        provider = SlowFakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, _ = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        task = asyncio.create_task(service.run_daily_search(NOW))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        self.store.close()
        self.store = NotificationStore(":memory:")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_AC9_ack_reply_failure_logs_warning_and_still_pushes_results(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        line.fail_reply_request_at = 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            await service.handle_immediate_query(ReplyTarget("reply-token"), line_recipient("user-id"))
        self.assertTrue(
            any("in-progress ACK failed" in record.getMessage() for record in logs.records)
        )
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(line.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(len(line.pushes), 1)
        self.assertIn("TPE ⇄ FUK", message_text_content(line.pushes[0][1]))

    async def test_AC7_slow_query_acks_before_provider_then_pushes_result(
        self,
    ) -> None:
        provider = SlowFakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        task = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("reply-token"), line_recipient("user-id"))
        )
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        # The ACK reply is already sent before the provider starts.
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(line.push_requests, [])
        provider.release.set()
        await asyncio.wait_for(task, timeout=2)
        self.assertEqual(len(line.push_requests), 1)
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(line.push_requests[0][1][0])
        )


class PlanAwareProvider:
    configured = True

    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.plans = []
        self.calls = 0

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.calls += 1
        self.plans.append(criteria)
        return self.behavior(criteria)


class GatedPlanProvider:
    configured = True

    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.plans = []
        self.calls = 0
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def search(self, criteria, *, now, max_stops: int | None = None):
        self.calls += 1
        self.plans.append(criteria)
        if self.calls == 1:
            self.first_started.set()
            await self.release_first.wait()
        return self.behavior(criteria)


class FirstReplyBlockingLineClient(FakeLineClient):
    def __init__(self) -> None:
        super().__init__()
        self.first_reply_started = asyncio.Event()
        self.release_first_reply = asyncio.Event()
        self._reply_count = 0

    async def reply(self, target: ReplyTarget, messages: tuple) -> None:
        self._reply_count += 1
        if self._reply_count == 1:
            self.first_reply_started.set()
            await self.release_first_reply.wait()
        await super().reply(target, messages)


class BlockingReplyLineClient(FakeLineClient):
    def __init__(self) -> None:
        super().__init__()
        self.reply_started = asyncio.Event()
        self.release_reply = asyncio.Event()
        self.events: list[tuple[str, str]] = []

    async def reply(self, target: ReplyTarget, messages: tuple) -> None:
        text = messages[0].text
        self.events.append(("reply_start", text))
        self.reply_started.set()
        await self.release_reply.wait()
        await super().reply(target, messages)
        self.events.append(("reply_end", text))

    async def push(self, recipient_id: str, messages: tuple) -> None:
        self.events.append(("push", recipient_id))
        await super().push(recipient_id, messages)


def results_for_plan(plan):
    airline_code = plan.airlines[0] if plan.airlines else "CI"
    return (
        make_date_result(
            plan.date_start,
            return_date=plan.date_end,
            offers=(
                make_offer(
                    origin=plan.origin,
                    destination=plan.destination,
                    departure_date=plan.date_start,
                    return_date=plan.date_end,
                    airline=f"航空公司 {airline_code}",
                    airline_code=airline_code,
                ),
            ),
        ),
    )


class SearchSettingsPersonalizationTests(ServiceTestsBase):
    async def test_AC1_AC3_personal_settings_effective_criteria_and_cache(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI", "CX", "JL", "JX"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-b")
        )
        self.assertEqual(
            [
                (plan.destination, plan.date_start, plan.date_end, plan.airlines)
                for plan in provider.plans
            ],
            [
                (
                    "KIX",
                    date(2027, 2, 8),
                    date(2027, 2, 15),
                    ("BR", "CI", "CX", "JL", "JX"),
                ),
                (
                    "FUK",
                    date(2027, 2, 8),
                    date(2027, 2, 21),
                    (),
                ),
            ],
        )
        a_result = line.push_requests[0][1][0]
        b_result = line.push_requests[1][1][0]
        self.assertIn("TPE ⇄ KIX", message_text_content(a_result))
        self.assertIn("回程 2027-02-15", message_text_content(a_result))
        self.assertIn("回程 2027-02-21", message_text_content(b_result))
        self.assertEqual(self.store.search_count(NOW.date()), 2)

        pushes_before = len(line.push_requests)
        replies_before = len(line.reply_requests)
        await service.handle_immediate_query(
            ReplyTarget("q3"), line_recipient("U-a")
        )
        cached = line.reply_requests[replies_before][1][0]
        self.assertEqual(cached, a_result)
        self.assertEqual(len(line.push_requests), pushes_before)
        self.assertEqual(len(provider.plans), 2)

        # Clearing overrides restores config/default criteria.
        self.store.save_user_search_settings(
            "line:U-a", UserSearchSettings(), NOW
        )
        # Also clear the notify row: the original scenario reset both, and
        # depending on "no notify was seeded" would silently break if this
        # test later gains a notify seed.
        clear_notify_and_today_push_state(
            self.store, "line:U-a", NOW.date()
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.date_start, date(2026, 12, 15))
        self.assertEqual(criteria.date_end, date(2026, 12, 22))
        self.assertEqual(
            criteria.airlines, ()
        )
        self.assertEqual(provider.plans[0].date_end, date(2027, 2, 15))
        self.assertEqual(provider.plans[1].date_end, date(2027, 2, 21))
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_effective_criteria_read_only_does_not_persist_normalization(
        self,
    ) -> None:
        service, _, _ = self.make_service(line_user_ids=("U-a",))
        old_start = date(2026, 12, 10)
        old_end = date(2026, 12, 17)
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX", date_start=old_start, date_end=old_end
            ),
            NOW,
        )
        shifted = service.effective_criteria(
            line_recipient("U-a"),
            today=NOW.date(),
            persist_normalized=False,
        )
        self.assertEqual(shifted.date_start, date(2026, 12, 15))
        self.assertEqual(shifted.date_end, date(2026, 12, 22))
        stored = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(stored.date_start, old_start)
        self.assertEqual(stored.date_end, old_end)
        self.assertEqual(stored.destination, "KIX")

        # Default behavior still persists normalized overrides (query/commands).
        persisted = service.effective_criteria(
            line_recipient("U-a"), today=NOW.date()
        )
        self.assertEqual(persisted.date_start, date(2026, 12, 15))
        stored = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(stored.date_start, date(2026, 12, 15))
        self.assertEqual(stored.date_end, date(2026, 12, 22))

    async def test_AC_A2b_long_date_range_persists_across_restart(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        settings = make_settings(self.root)
        line = FakeLineClient()
        first_store = NotificationStore(settings.state_path)
        try:
            first_store.save_user_search_settings(
                "line:U-a",
                UserSearchSettings(
                    date_start=date(2027, 1, 1),
                    date_end=date(2027, 3, 1),
                ),
                NOW,
            )
            self.assertEqual(
                first_store.get_user_search_settings("line:U-a"),
                UserSearchSettings(
                    date_start=date(2027, 1, 1),
                    date_end=date(2027, 3, 1),
                ),
            )
        finally:
            first_store.close()

        second_store = NotificationStore(settings.state_path)
        try:
            second_service = TravelBotService(
                settings,
                provider,
                line_router(line),
                second_store,
                clock=lambda: NOW,
            )
            criteria = second_service.effective_criteria(
                line_recipient("U-a")
            )
            self.assertEqual(criteria.date_start, date(2027, 1, 1))
            self.assertEqual(criteria.date_end, date(2027, 3, 1))
            outcome = await second_service.search(
                manual=True, criteria=criteria
            )
            self.assertEqual(outcome.status, "results")
            self.assertEqual(len(provider.plans), 1)
            plan = provider.plans[-1]
            self.assertEqual(plan.date_start, date(2027, 1, 1))
            self.assertEqual(plan.date_end, date(2027, 3, 1))
        finally:
            second_store.close()

    async def test_AC4_AC18_cache_key_includes_destination_dates_and_airlines(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
        )
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(destination="KIX"),
            NOW,
        )
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-a")
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        await service.handle_immediate_query(
            ReplyTarget("q3"), line_recipient("U-a")
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("BR", "CX", "IT", "JL", "JX"),
            ),
            NOW,
        )
        await service.handle_immediate_query(
            ReplyTarget("q4"), line_recipient("U-a")
        )
        self.assertEqual(len(provider.plans), 4)
        self.assertEqual(
            [
                (plan.destination, plan.date_start, plan.date_end, plan.airlines)
                for plan in provider.plans
            ],
            [
                (
                    "FUK",
                    date(2026, 12, 15),
                    date(2026, 12, 22),
                    (),
                ),
                (
                    "KIX",
                    date(2026, 12, 15),
                    date(2026, 12, 22),
                    (),
                ),
                (
                    "KIX",
                    date(2027, 2, 8),
                    date(2027, 2, 21),
                    (),
                ),
                (
                    "KIX",
                    date(2027, 2, 8),
                    date(2027, 2, 21),
                    ("BR", "CX", "IT", "JL", "JX"),
                ),
            ],
        )
        self.assertEqual(self.store.search_count(NOW.date()), 4)

    async def test_AC6_default_dates_are_dynamic_and_reset_restores_them(
        self,
    ) -> None:
        service, _, line = self.make_service()
        service._clock = lambda: datetime(
            2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 24))
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        # Clearing overrides restores the dynamic default dates.
        self.store.save_user_search_settings(
            "line:U-a", UserSearchSettings(), NOW
        )
        # Also clear the notify row: the original scenario reset both, and
        # depending on "no notify was seeded" would silently break if this
        # test later gains a notify seed.
        clear_notify_and_today_push_state(
            self.store, "line:U-a", NOW.date()
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 24))

    async def test_AC3_daily_push_uses_tomorrow_pair_without_personal_dates(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
        )
        self.store.register_recipient(LINE_CHANNEL, "U-a", NOW)
        self.seed_notify("line:U-a")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 1)
        plan = provider.plans[0]
        self.assertEqual(plan.date_start, date(2026, 12, 15))
        self.assertEqual(plan.date_end, date(2026, 12, 22))
        self.assertIn(
            "回程 2026-12-22",
            message_text_content(line.push_requests[0][1][0]),
        )

    async def test_AC4_personal_dates_win_across_days_until_reset(self) -> None:
        service, provider, line = self.make_service()
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        service._clock = lambda: datetime(
            2027, 1, 2, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 2, 21))
        # Clearing overrides restores the dynamic default dates.
        self.store.save_user_search_settings(
            "line:U-a", UserSearchSettings(), NOW
        )
        # Also clear the notify row: the original scenario reset both, and
        # depending on "no notify was seeded" would silently break if this
        # test later gains a notify seed.
        clear_notify_and_today_push_state(
            self.store, "line:U-a", NOW.date()
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2027, 1, 3))
        self.assertEqual(criteria.date_end, date(2027, 1, 10))
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)


class GroupedDailyRunTests(ServiceTestsBase):
    async def test_AC8_daily_push_groups_by_full_effective_criteria(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
        )
        self.seed_notify("line:U-a", "line:U-b", "line:U-c")
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("CI", "BR"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-c",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [
                (plan.destination, plan.date_start, plan.date_end, plan.airlines)
                for plan in provider.plans
            ],
            [
                (
                    "KIX",
                    date(2027, 2, 8),
                    date(2027, 2, 15),
                    ("BR", "CI"),
                ),
                (
                    "FUK",
                    date(2027, 2, 8),
                    date(2027, 2, 13),
                    ("JL",),
                ),
            ],
        )
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-c", "U-b"],
        )
        by_recipient = {
            recipient: messages[0] for recipient, messages in line.push_requests
        }
        self.assertEqual(
            by_recipient["U-a"],
            by_recipient["U-c"],
        )
        self.assertIn("TPE ⇄ KIX", message_text_content(by_recipient["U-a"]))
        self.assertIn("回程 2027-02-15", message_text_content(by_recipient["U-a"]))
        self.assertIn("航空公司 BR", message_text_content(by_recipient["U-a"]))
        self.assertIn("TPE ⇄ FUK", message_text_content(by_recipient["U-b"]))
        self.assertIn("回程 2027-02-13", message_text_content(by_recipient["U-b"]))
        self.assertIn("航空公司 JL", message_text_content(by_recipient["U-b"]))

    async def test_AC18_daily_push_groups_by_airlines_only(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
        )
        self.seed_notify("line:U-a", "line:U-b", "line:U-c")
        for recipient, airlines in (
            ("line:U-a", ("BR", "CI")),
            ("line:U-b", ("CI", "BR")),
            ("line:U-c", ("JL",)),
        ):
            self.store.save_user_search_settings(
                recipient,
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=airlines,
                ),
                NOW,
            )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [
                (plan.date_start, plan.date_end, plan.airlines)
                for plan in provider.plans
            ],
            [
                (date(2027, 2, 8), date(2027, 2, 15), ("BR", "CI")),
                (date(2027, 2, 8), date(2027, 2, 15), ("JL",)),
            ],
        )
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b", "U-c"],
        )
        by_recipient = {
            recipient: messages[0] for recipient, messages in line.push_requests
        }
        self.assertEqual(by_recipient["U-a"], by_recipient["U-b"])
        self.assertIn("航空公司 BR", message_text_content(by_recipient["U-a"]))
        self.assertIn("航空公司 JL", message_text_content(by_recipient["U-c"]))
        self.assertNotIn("JL", message_text_content(by_recipient["U-a"]))

    async def test_AC10_grouped_daily_push_not_blocked_by_short_rate_limit(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
            daily_search_limit=10,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        self.seed_notify("line:U-a", "line:U-b")
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        self.assertEqual(
            self.store.claim_search(
                NOW.date(),
                NOW,
                daily_limit=10,
                max_queries=1,
                window_minutes=60,
            ),
            "claimed",
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.store.search_count(NOW.date()), 3)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 3)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )

    async def test_AC6_one_group_failure_does_not_block_other_group(self) -> None:
        def behavior(plan):
            if plan.airlines == ("JL",):
                raise RuntimeError("blocked")
            return results_for_plan(plan)

        provider = PlanAwareProvider(behavior)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "provider_error",
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertIn(
            "回程 2027-02-15", message_text_content(line.push_requests[0][1][0])
        )
        self.assertEqual(provider.calls, 2)

    async def test_AC6_grouped_push_failure_is_isolated(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
        )
        self.seed_notify("line:U-a", "line:U-b", "line:U-c")
        for user_id in ("line:U-a", "line:U-c"):
            self.store.save_user_search_settings(
                user_id,
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=("BR", "CI"),
                ),
                NOW,
            )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        line.fail_push_request_at = 1
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "delivery_error",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-c", NOW.date()),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "notified",
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-c", "U-b"],
        )
        self.assertEqual(
            [recipient for recipient, _ in line.pushes], ["U-c", "U-b"]
        )

    async def test_AC6_one_group_success_and_another_quota_exhausted(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            daily_search_limit=1,
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "quota_exhausted",
        )
        self.assertEqual(
            [(plan.date_end, plan.airlines) for plan in provider.plans],
            [(date(2027, 2, 15), ("BR", "CI"))],
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )

    async def test_AC6_all_groups_quota_exhausted_does_not_push(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            daily_search_limit=1,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        self.assertEqual(
            self.store.claim_search(
                NOW.date(),
                NOW,
                daily_limit=1,
                max_queries=1,
                window_minutes=60,
            ),
            "claimed",
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "quota_exhausted")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "quota_exhausted",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "quota_exhausted",
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])

    async def test_AC6b_multi_group_status_matrix(self) -> None:
        async def run_case(
            behavior, *, expected, push_expected, expected_states
        ):
            self.store.close()
            self.store = NotificationStore(":memory:")
            provider = PlanAwareProvider(behavior)
            service, provider, line = self.make_service(
                provider,  # type: ignore[arg-type]
                line_user_ids=("U-a", "U-b"),
            )
            self.seed_notify("line:U-a", "line:U-b")
            self.store.save_user_search_settings(
                "line:U-a",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=("BR", "CI"),
                ),
                NOW,
            )
            self.store.save_user_search_settings(
                "line:U-b",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                    airlines=("JL",),
                ),
                NOW,
            )
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, expected)
            self.assertEqual(
                self.store.get_daily_push_state("line:U-a", NOW.date()),
                expected_states[0],
            )
            self.assertEqual(
                self.store.get_daily_push_state("line:U-b", NOW.date()),
                expected_states[1],
            )
            self.assertEqual(bool(line.push_requests), push_expected)

        def all_no_results(plan):
            return (
                make_date_result(
                    plan.date_start,
                    return_date=plan.date_end,
                    status="no_results",
                ),
            )

        def all_errors(plan):
            raise RuntimeError("blocked")

        def mixed_failure(plan):
            if plan.airlines == ("BR", "CI"):
                raise RuntimeError("blocked")
            return all_no_results(plan)

        await run_case(
            all_no_results,
            expected="no_matches",
            push_expected=False,
            expected_states=("no_matches", "no_matches"),
        )
        await run_case(
            all_errors,
            expected="provider_error",
            push_expected=False,
            expected_states=("provider_error", "provider_error"),
        )
        await run_case(
            mixed_failure,
            expected="delivery_error",
            push_expected=False,
            expected_states=("provider_error", "no_matches"),
        )

    async def test_AC14_group_query_error_is_silent_and_marks_notified_partial(
        self,
    ) -> None:
        def behavior(plan):
            if plan.airlines == ("BR", "CI"):
                return (
                    make_date_result(
                        plan.date_start,
                        return_date=plan.date_end,
                        status="error",
                        error_message="blocked",
                    ),
                )
            return results_for_plan(plan)

        provider = PlanAwareProvider(behavior)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "provider_error",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            "notified",
        )
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(line.push_requests[0][0], "U-b")
        content = message_text_content(line.push_requests[0][1][0])
        self.assertIn("回程 2027-02-13", content)
        self.assertNotIn("部分日期查價失敗", content)
        self.assertNotIn("查價失敗", content)
        self.assertEqual(provider.calls, 2)

    async def test_AC8_daily_group_uses_settings_snapshot_while_waiting_for_lock(
        self,
    ) -> None:
        # First call parks until released; later calls use the same
        # per-criteria results immediately.
        provider = BlockingProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,
            line_user_ids=("U-a", "U-b"),
        )
        self.seed_notify("line:U-a", "line:U-b")
        for user_id in ("line:U-a", "line:U-b"):
            self.store.save_user_search_settings(
                user_id,
                UserSearchSettings(
                    destination="FUK",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                    airlines=("BR", "CI"),
                ),
                NOW,
            )
        first = asyncio.create_task(
            service.search(criteria=make_criteria(destination="KIX"))
        )
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        daily = asyncio.create_task(service.run_daily_search(NOW))
        for _ in range(50):
            if service._search_lock._waiters:
                break
            await asyncio.sleep(0)
        self.assertTrue(service._search_lock._waiters)
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("JL",),
            ),
            NOW,
        )
        provider.release.set()
        await asyncio.wait_for(asyncio.gather(first, daily), timeout=2)
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(provider.plans[1].destination, "FUK")
        self.assertEqual(provider.plans[1].date_start, date(2027, 2, 8))
        self.assertEqual(provider.plans[1].date_end, date(2027, 2, 13))
        self.assertEqual(provider.plans[1].airlines, ("BR", "CI"))
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )
        for _, messages in line.push_requests:
            text = message_text_content(messages[0])
            self.assertIn("TPE ⇄ FUK", text)
            self.assertIn("回程 2027-02-13", text)
            self.assertNotIn("KIX", text)

    async def test_AC8_daily_search_rechecks_dynamic_dates_across_midnight(
        self,
    ) -> None:
        class MidnightProvider:
            configured = True

            def __init__(self) -> None:
                self.plans = []
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def search(self, criteria, *, now, max_stops: int | None = None):
                self.plans.append(criteria)
                if len(self.plans) == 1:
                    self.started.set()
                    await self.release.wait()
                return results_for_plan(criteria)

        provider = MidnightProvider()
        service, provider, line = self.make_service(provider)
        clock = [
            datetime(
                2026, 12, 14, 23, 59, 50, tzinfo=ZoneInfo("Asia/Taipei")
            )
        ]
        service._clock = lambda: clock[0]
        seed_notify_setting(
            self.store, "line:U-allowed", "23:59", date(2026, 12, 14), clock[0]
        )
        first = asyncio.create_task(service.search(criteria=self.search_criteria))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        daily = asyncio.create_task(service.run_daily_search(clock[0]))
        for _ in range(50):
            if service._search_lock._waiters:
                break
            await asyncio.sleep(0)
        self.assertTrue(service._search_lock._waiters)
        clock[0] = datetime(
            2026, 12, 15, 0, 0, 10, tzinfo=ZoneInfo("Asia/Taipei")
        )
        provider.release.set()
        first_outcome, daily_result = await asyncio.wait_for(
            asyncio.gather(first, daily), timeout=2
        )
        self.assertEqual(first_outcome.status, "results")
        self.assertEqual(daily_result.status, "notified")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(
            provider.plans[1].date_start, date(2026, 12, 16)
        )
        self.assertEqual(provider.plans[1].date_end, date(2026, 12, 23))
        self.assertEqual(
            self.store.search_count(date(2026, 12, 14)), 1
        )
        self.assertEqual(
            self.store.search_count(date(2026, 12, 15)), 1
        )
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state(
                "line:U-allowed", date(2026, 12, 14)
            ),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state(
                "line:U-allowed", date(2026, 12, 15)
            ),
            "notified",
        )
        again = await service.run_daily_search(
            datetime(
                2026, 12, 14, 23, 59, tzinfo=ZoneInfo("Asia/Taipei")
            )
        )
        self.assertEqual(again.status, "no_due_users")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(len(line.push_requests), 1)
        # The push delivered after midnight counts as that local day's one
        # push, so 23:59 on the new day must not push a second time.
        next_day_slot = await service.run_daily_search(
            datetime(
                2026, 12, 15, 23, 59, tzinfo=ZoneInfo("Asia/Taipei")
            )
        )
        self.assertEqual(next_day_slot.status, "no_due_users")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(len(line.push_requests), 1)

    async def test_AC6b_single_group_existing_statuses_unchanged(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        service.format_push_messages = lambda channel, outcome: ()  # type: ignore[method-assign]
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-allowed", NOW.date()),
            "message_too_long",
        )
        self.assertEqual(line.push_requests, [])

        self.store.close()
        self.store = NotificationStore(":memory:")
        unconfigured = FakeFlightProvider(configured=False)
        service, _, line = self.make_service(
            unconfigured,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.seed_notify("line:U-allowed")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "source_unconfigured")
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-allowed", NOW.date())
        )
        self.assertEqual(line.push_requests, [])


class ImmediateQueryAckTests(ServiceTestsBase):
    async def test_AC7_ack_reply_must_finish_before_result_push(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        line = BlockingReplyLineClient()
        service, provider, line = self.make_service(
            provider,
            line=line,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        task = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("reply"), line_recipient("U-a"))
        )
        await asyncio.wait_for(line.reply_started.wait(), timeout=1)
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        line.release_reply.set()
        await asyncio.wait_for(task, timeout=1)
        self.assertEqual(
            line.events,
            [
                ("reply_start", QUERY_IN_PROGRESS_MESSAGE),
                ("reply_end", QUERY_IN_PROGRESS_MESSAGE),
                ("push", "U-a"),
            ],
        )
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(len(line.push_requests), 1)

    async def test_AC8_direct_status_replies_have_no_ack_or_push(self) -> None:
        unconfigured = FakeFlightProvider(configured=False)
        service, _, line = self.make_service(
            unconfigured,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        await service.handle_immediate_query(ReplyTarget("r1"), line_recipient("U-a"))
        self.assertEqual(
            line.reply_requests[0][1][0].text, SOURCE_UNCONFIGURED_MESSAGE
        )
        self.assertEqual(line.push_requests, [])

        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), status="no_results"),)
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        await service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-a"))
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            line.push_requests[0][1][0].text, NO_PUSH_CONTENT_MESSAGE
        )

    async def test_AC7b_concurrent_same_criteria_shares_one_search(
        self,
    ) -> None:
        provider = CountingProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r1"), line_recipient("U-a"))
        )
        second = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-a"))
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        for _ in range(20):
            if len(line.reply_requests) >= 2:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(line.reply_requests), 2)
        self.assertEqual(
            [request[1][0].text for request in line.reply_requests],
            [QUERY_IN_PROGRESS_MESSAGE, QUERY_IN_PROGRESS_MESSAGE],
        )
        provider.release_first.set()
        await asyncio.wait_for(
            asyncio.gather(first, second), timeout=1
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(len(line.push_requests), 2)
        self.assertTrue(
            all(isinstance(messages[0], CarouselMessage) for _, messages in line.push_requests)
        )

    async def test_AC7b_first_failure_allows_waiting_request_to_retry(
        self,
    ) -> None:
        provider = FailOnceProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        first = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r1"), line_recipient("U-a"))
        )
        second = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-a"))
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        for _ in range(20):
            if len(line.reply_requests) >= 2:
                break
            await asyncio.sleep(0)
        provider.release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(len(line.push_requests), 2)
        pushed_messages = [messages[0] for _, messages in line.push_requests]
        self.assertIn(GLOBAL_ERROR_MESSAGE, [m.text for m in pushed_messages if isinstance(m, StatusMessage)])
        self.assertTrue(any(isinstance(m, CarouselMessage) for m in pushed_messages))

    async def test_AC7b_quota_stolen_after_both_prechecks_pushes_quota_message(
        self,
    ) -> None:
        provider = FailOnceProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            )
        )
        line = FirstReplyBlockingLineClient()
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line=line,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=1,
        )
        # The first request passes its precheck and blocks on its ACK reply,
        # before it can claim the single search quota.
        first = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r1"), line_recipient("U-a"))
        )
        await asyncio.wait_for(line.first_reply_started.wait(), timeout=1)
        second = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-a"))
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        # The second request's ACK was sent; release the first ACK so both
        # requests have received ACK before the quota is spent or fails.
        line.release_first_reply.set()
        for _ in range(20):
            if len(line.reply_requests) >= 2:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(line.reply_requests), 2)
        self.assertEqual(
            [request[1][0].text for request in line.reply_requests],
            [QUERY_IN_PROGRESS_MESSAGE, QUERY_IN_PROGRESS_MESSAGE],
        )
        provider.release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            {messages[0].text for _, messages in line.push_requests},
            {GLOBAL_ERROR_MESSAGE, QUOTA_EXHAUSTED_MESSAGE},
        )

    async def test_AC7c_concurrent_different_airlines_searches_both(
        self,
    ) -> None:
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            line_user_ids=("U-a", "U-b"),
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("BR", "CX", "IT", "JL", "JX"),
            ),
            NOW,
        )
        first = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r1"), line_recipient("U-a"))
        )
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        second = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-b"))
        )
        for _ in range(20):
            if len(line.reply_requests) >= 2:
                break
            await asyncio.sleep(0)
        provider.release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        self.assertEqual(
            [plan.airlines for plan in provider.plans],
            [
                ("BR", "CX", "IT", "JL", "JX"),
                (),
            ],
        )
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(len(line.push_requests), 2)
        self.assertTrue(
            all(isinstance(messages[0], CarouselMessage) for _, messages in line.push_requests)
        )

    async def test_AC7c_cross_midnight_waiting_request_rechecks_date(
        self,
    ) -> None:
        provider = BlockingProvider(
            lambda criteria: (
                make_date_result(
                    date(2027, 2, 8),
                    offers=(make_offer(),),
                ),
            ),
            block_on_call=None,
        )
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        clock = [
            datetime(2026, 12, 14, 23, 59, 50, tzinfo=ZoneInfo("Asia/Taipei"))
        ]
        service._clock = lambda: clock[0]
        first = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r1"), line_recipient("U-a"))
        )
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        second = asyncio.create_task(
            service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-a"))
        )
        for _ in range(20):
            if len(line.reply_requests) >= 2 and service._search_lock._waiters:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(line.reply_requests), 2)
        self.assertTrue(service._search_lock._waiters)
        clock[0] = datetime(
            2026, 12, 15, 0, 0, 10, tzinfo=ZoneInfo("Asia/Taipei")
        )
        provider.release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(
            self.store.search_count(date(2026, 12, 14)), 1
        )
        self.assertEqual(
            self.store.search_count(date(2026, 12, 15)), 1
        )
        self.assertEqual(len(line.push_requests), 2)
        self.assertTrue(
            all(isinstance(messages[0], CarouselMessage) for _, messages in line.push_requests)
        )


class DefaultCriteriaAndValidationTests(ServiceTestsBase):
    async def test_AC_A1_default_pair_provider_called_once_and_recomputed_next_day(
        self,
    ) -> None:
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                2,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            clock=datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI),
        )
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        self.assertEqual(provider.calls, 1)
        plan = provider.plans[0]
        self.assertEqual(plan.origin, "TPE")
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.date_start, date(2026, 12, 22))
        self.assertEqual(plan.date_end, date(2026, 12, 29))
        self.assertEqual(
            plan.airlines, ()
        )
        self.assertEqual(len(line.push_requests), 1)
        messages = line.push_requests[0][1]
        offers = [offer for message in messages for offer in message.offers]
        self.assertEqual(len(offers), 2)
        self.assertTrue(
            all(offer.departure_date == date(2026, 12, 22) for offer in offers)
        )
        self.assertTrue(
            all(offer.return_date == date(2026, 12, 29) for offer in offers)
        )
        content = message_text_content(messages[0])
        self.assertIn("去程 2026-12-22", content)
        self.assertIn("回程 2026-12-29", content)

        service._clock = lambda: datetime(
            2026, 12, 22, 9, 0, tzinfo=TAIPEI
        )
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-a")
        )
        self.assertEqual(provider.calls, 2)
        next_plan = provider.plans[1]
        self.assertEqual(next_plan.date_start, date(2026, 12, 23))
        self.assertEqual(next_plan.date_end, date(2026, 12, 30))
        next_offers = [
            offer
            for message in line.push_requests[-1][1]
            for offer in message.offers
        ]
        self.assertTrue(
            all(offer.departure_date == date(2026, 12, 23) for offer in next_offers)
        )
        self.assertTrue(
            all(offer.return_date == date(2026, 12, 30) for offer in next_offers)
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 22)), 1)

    async def test_AC_A2_long_date_range_via_dates_queries_only_that_pair(
        self,
    ) -> None:
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                1,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            clock=datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI),
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2027, 1, 1),
                date_end=date(2027, 3, 1),
            ),
            datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 1, 1),
                date_end=date(2027, 3, 1),
            ),
        )
        self.assertEqual(provider.calls, 0)
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        self.assertEqual(provider.calls, 1)
        plan = provider.plans[0]
        self.assertEqual(plan.date_start, date(2027, 1, 1))
        self.assertEqual(plan.date_end, date(2027, 3, 1))
        self.assertEqual((plan.date_end - plan.date_start).days, 59)
        offers = [
            offer
            for message in line.push_requests[0][1]
            for offer in message.offers
        ]
        self.assertEqual(
            {(offer.departure_date, offer.return_date) for offer in offers},
            {(date(2027, 1, 1), date(2027, 3, 1))},
        )

    async def test_AC_A3_date_validation_rejects_without_provider_or_quota(
        self,
    ) -> None:
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                1,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            clock=datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI),
        )
        for start, end in (
            (date(2027, 1, 10), date(2027, 1, 9)),
            (date(2026, 12, 20), date(2026, 12, 27)),
        ):
            with self.subTest(start=start, end=end):
                with self.assertRaises(SearchValidationError) as raised:
                    await service.search(
                        criteria=make_criteria(date_start=start, date_end=end)
                    )
                self.assertIn(raised.exception.field, {"date_start"})
        self.assertEqual(provider.calls, 0)
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 0)

        # Same-day trip starting today is allowed through the service search.
        outcome = await service.search(
            criteria=make_criteria(
                date_start=date(2026, 12, 21),
                date_end=date(2026, 12, 21),
            )
        )
        self.assertEqual(outcome.status, "results")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(provider.plans[0].date_start, date(2026, 12, 21))
        self.assertEqual(provider.plans[0].date_end, date(2026, 12, 21))
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 1)

        # Invalid calendar dates are rejected by parse_date_value/criteria.
        for start, end in (
            (date(2027, 1, 10), date(2027, 1, 9)),
            (date(2026, 12, 20), date(2026, 12, 27)),
        ):
            with self.subTest(start=start, end=end):
                with self.assertRaises(SearchValidationError):
                    await service.search(
                        criteria=make_criteria(date_start=start, date_end=end)
                    )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 1)

    async def test_AC_A19_expired_dates_shift_persist_restart_and_boundaries(
        self,
    ) -> None:
        clock = datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI)
        settings = make_settings(self.root)
        path = self.root / "state.sqlite3"
        store = NotificationStore(path)
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                1,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        line = FakeLineClient()
        try:
            service = TravelBotService(
                settings,
                provider,  # type: ignore[arg-type]
                line_router(line),
                store,
                clock=lambda: clock,
            )
            store.save_user_search_settings(
                "line:U-a",
                UserSearchSettings(
                    date_start=date(2026, 11, 20),
                    date_end=date(2026, 11, 25),
                ),
                clock,
            )
            await service.handle_immediate_query(
                ReplyTarget("q1"), line_recipient("U-a")
            )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(
                (provider.plans[0].date_start, provider.plans[0].date_end),
                (date(2026, 12, 22), date(2026, 12, 27)),
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-a"),
                UserSearchSettings(
                    date_start=date(2026, 12, 22),
                    date_end=date(2026, 12, 27),
                ),
            )
            self.assertIn(
                "回程 2026-12-27",
                message_text_content(line.push_requests[0][1][0]),
            )

            store.save_user_search_settings(
                "line:U-b",
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2026, 11, 20),
                    date_end=date(2026, 11, 25),
                ),
                clock,
            )
            shifted = service.effective_criteria(line_recipient("U-b"))
            self.assertEqual(shifted.date_start, date(2026, 12, 22))
            self.assertEqual(shifted.date_end, date(2026, 12, 27))
            self.assertEqual(
                store.get_user_search_settings("line:U-b"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2026, 12, 22),
                    date_end=date(2026, 12, 27),
                ),
            )

            # Stored start == today is not shifted.
            store.save_user_search_settings(
                "line:U-c",
                UserSearchSettings(
                    date_start=date(2026, 12, 21),
                    date_end=date(2026, 12, 28),
                ),
                clock,
            )
            today_criteria = service.effective_criteria(line_recipient("U-c"))
            self.assertEqual(today_criteria.date_start, date(2026, 12, 21))
            self.assertEqual(today_criteria.date_end, date(2026, 12, 28))
            self.assertEqual(
                store.get_user_search_settings("line:U-c"),
                UserSearchSettings(
                    date_start=date(2026, 12, 21),
                    date_end=date(2026, 12, 28),
                ),
            )

            # Future stored dates are kept as-is.
            store.save_user_search_settings(
                "line:U-d",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 4, 1),
                ),
                clock,
            )
            future_criteria = service.effective_criteria(line_recipient("U-d"))
            self.assertEqual(future_criteria.date_start, date(2027, 2, 8))
            self.assertEqual(future_criteria.date_end, date(2027, 4, 1))
            self.assertEqual(
                store.get_user_search_settings("line:U-d"),
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 4, 1),
                ),
            )

            # Unset dates remain the dynamic tomorrow/+7 default and are not
            # persisted as overrides.
            default = service.effective_criteria(line_recipient("U-e"))
            self.assertEqual(default.date_start, date(2026, 12, 22))
            self.assertEqual(default.date_end, date(2026, 12, 29))
            self.assertEqual(
                store.get_user_search_settings("line:U-e"),
                UserSearchSettings(),
            )
        finally:
            store.close()

        reopened = NotificationStore(path)
        try:
            self.assertEqual(
                reopened.get_user_search_settings("line:U-a"),
                UserSearchSettings(
                    date_start=date(2026, 12, 22),
                    date_end=date(2026, 12, 27),
                ),
            )
            self.assertEqual(
                reopened.get_user_search_settings("line:U-b"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2026, 12, 22),
                    date_end=date(2026, 12, 27),
                ),
            )
            reopened_service = TravelBotService(
                settings,
                FakeFlightProvider(),
                line_router(FakeLineClient()),
                reopened,
                clock=lambda: clock,
            )
            criteria = reopened_service.effective_criteria(
                line_recipient("U-a")
            )
            self.assertEqual(criteria.date_start, date(2026, 12, 22))
            self.assertEqual(criteria.date_end, date(2026, 12, 27))
        finally:
            reopened.close()


    async def test_AC_A19_expired_dates_not_shifted_twice_across_midnight_lock(
        self,
    ) -> None:
        class MidnightProvider:
            configured = True

            def __init__(self) -> None:
                self.plans = []
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def search(self, criteria, *, now, max_stops: int | None = None):
                self.plans.append(criteria)
                if len(self.plans) == 1:
                    self.started.set()
                    await self.release.wait()
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        offers=make_offers_for(
                            1,
                            departure_date=criteria.date_start,
                            return_date=criteria.date_end,
                        ),
                    ),
                )

        provider = MidnightProvider()
        clock = [
            datetime(2026, 12, 21, 23, 59, 50, tzinfo=TAIPEI)
        ]
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            clock=clock[0],
        )
        service._clock = lambda: clock[0]
        seed_notify_setting(
            self.store, "line:U-a", "23:59", date(2026, 12, 21), clock[0]
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=date(2026, 11, 20),
                date_end=date(2026, 11, 25),
            ),
            clock[0],
        )
        first = asyncio.create_task(
            service.search(
                criteria=make_criteria(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                )
            )
        )
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        daily = asyncio.create_task(service.run_daily_search(clock[0]))
        for _ in range(50):
            if service._search_lock._waiters:
                break
            await asyncio.sleep(0)
        self.assertTrue(service._search_lock._waiters)
        clock[0] = datetime(
            2026, 12, 22, 0, 0, 10, tzinfo=TAIPEI
        )
        provider.release.set()
        await asyncio.wait_for(asyncio.gather(first, daily), timeout=2)
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(provider.plans[1].date_start, date(2026, 12, 22))
        self.assertEqual(provider.plans[1].date_end, date(2026, 12, 27))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2026, 12, 22),
                date_end=date(2026, 12, 27),
            ),
        )
        self.assertTrue(
            any(
                "回程 2026-12-27" in message_text_content(message)
                for _, messages in line.push_requests
                for message in messages
            )
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 21)),
            "notified",
        )


class ResultCompositionServiceTests(ServiceTestsBase):
    async def test_AC_A11_A12_A13_line_query_daily_push_top20_split_and_cache(
        self,
    ) -> None:
        provider = PairOfferProvider(
            lambda plan: tuple(
                reversed(
                    make_offers_for(
                        23,
                        departure_date=plan.date_start,
                        return_date=plan.date_end,
                    )
                )
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 15),
        )
        self.seed_notify("line:U-a", result_limit=25)
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(provider.plans[0].date_start, date(2027, 2, 8))
        self.assertEqual(provider.plans[0].date_end, date(2027, 2, 15))
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(line.push_requests), 1)
        pushed = line.push_requests[0][1]
        self.assertEqual(len(pushed), 5)
        self.assertTrue(all(isinstance(m, CarouselMessage) for m in pushed))
        self.assertEqual([len(m.offers) for m in pushed], [5, 5, 5, 5, 3])
        flattened = [offer for m in pushed for offer in m.offers]
        self.assertEqual(
            [offer.total_price_twd for offer in flattened],
            list(range(10000, 10023)),
        )
        self.assertTrue(
            all(
                (offer.departure_date, offer.return_date)
                == (date(2027, 2, 8), date(2027, 2, 15))
                for offer in flattened
            )
        )
        rendered = [render_line_message(message) for message in pushed]
        self.assertEqual(len(rendered), 5)
        for page_index, (message, payload) in enumerate(zip(pushed, rendered)):
            self.assertEqual(payload["type"], "flex")
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_quick_reply_items(payload["quickReply"]["items"][1]["action"]["uri"]),
            )
            self.assertEqual(len(payload["quickReply"]["items"]), 2)
            lowest = 10000 + page_index * 5
            page_count = len(message.offers)  # type: ignore[union-attr]
            self.assertIn(
                f"TPE ⇄ FUK 低價機票提醒：{page_count} 筆，最低 NT${lowest:,}",
                payload["altText"],
            )
            content = message_text_content(message)
            self.assertNotIn("部分日期查價失敗", content)
            self.assertNotIn("⚠️", content)

        # Cache hit replies directly with the same split messages.
        replies_before = len(line.reply_requests)
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-a")
        )
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        cached = line.reply_requests[-1][1]
        self.assertEqual(cached, pushed)
        self.assertEqual([len(m.offers) for m in cached], [5, 5, 5, 5, 3])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(line.push_requests), 1)

        # Daily push reuses the cache and applies the same 25-offer limit.
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 23)
        self.assertEqual(len(line.push_requests), 2)
        daily = line.push_requests[1][1]
        self.assertEqual(len(daily), 5)
        self.assertEqual([len(m.offers) for m in daily], [5, 5, 5, 5, 3])
        delivered = [offer for m in daily for offer in m.offers]
        self.assertEqual(
            [offer.total_price_twd for offer in delivered],
            list(range(10000, 10023)),
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_AC_A11_A12_A13_telegram_query_daily_push_top20_split_and_cache(
        self,
    ) -> None:
        provider = PairOfferProvider(
            lambda plan: tuple(
                reversed(
                    make_offers_for(
                        23,
                        departure_date=plan.date_start,
                        return_date=plan.date_end,
                    )
                )
            )
        )
        telegram = FakeTelegramClient()
        service, provider, _ = self.make_service(
            provider,  # type: ignore[arg-type]
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=("123",),
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 15),
        )
        self.seed_notify("telegram:123", result_limit=25)
        recipient = Recipient(TELEGRAM_CHANNEL, "123")
        target = ReplyTarget("123", channel=TELEGRAM_CHANNEL)
        await service.handle_immediate_query(target, recipient)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(
            telegram.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(telegram.push_requests), 1)
        pushed = telegram.push_requests[0][1]
        self.assertEqual(len(pushed), 5)
        self.assertEqual([len(m.offers) for m in pushed], [5, 5, 5, 5, 3])
        flattened = [offer for m in pushed for offer in m.offers]
        self.assertEqual(
            [offer.total_price_twd for offer in flattened],
            list(range(10000, 10023)),
        )
        payloads = message_payloads(pushed)
        self.assertEqual(len(payloads), 5)
        for payload, message in zip(payloads, pushed):
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertNotIn("reply_markup", payload)
            text = str(payload["text"])
            self.assertLessEqual(len(text), 4096)
            self.assertEqual(
                text.count("✈️ 低價機票提醒"), len(message.offers)
            )
            self.assertIn("<a href=", text)
            self.assertIn("<blockquote expandable>", text)
            self.assertNotIn("部分日期查價失敗", text)
            self.assertNotIn("⚠️", text)

        # Cache hit replies directly with the same split messages.
        replies_before = len(telegram.reply_requests)
        await service.handle_immediate_query(target, recipient)
        self.assertEqual(len(telegram.reply_requests), replies_before + 1)
        cached = telegram.reply_requests[-1][1]
        self.assertEqual(cached, pushed)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(telegram.push_requests), 1)

        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 23)
        self.assertEqual(len(telegram.push_requests), 2)
        daily = telegram.push_requests[1][1]
        self.assertEqual(len(daily), 5)
        self.assertEqual([len(m.offers) for m in daily], [5, 5, 5, 5, 3])
        delivered = [offer for m in daily for offer in m.offers]
        self.assertEqual(
            [offer.total_price_twd for offer in delivered],
            list(range(10000, 10023)),
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_AC_A12_A13_page_splitting_for_12_7_and_5_offers(
        self,
    ) -> None:
        cases = (
            (12, [5, 5, 2]),
            (7, [5, 2]),
            (5, [5]),
            (1, [1]),
        )
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        for count, expected_sizes in cases:
            with self.subTest(count=count):
                self.store.close()
                self.store = NotificationStore(":memory:")
                offers = make_offers_for(
                    count,
                    departure_date=departure,
                    return_date=return_date,
                )
                provider = PairOfferProvider(lambda plan, offers=offers: offers)
                line = FakeLineClient()
                telegram = FakeTelegramClient()
                service, provider, line = self.make_service(
                    provider,  # type: ignore[arg-type]
                    line=line,
                    telegram=telegram,
                    line_user_ids=(),
                    telegram_chat_ids=(),
                    date_start=departure,
                    date_end=return_date,
                )
                outcome = await service.search(
                    manual=True, criteria=self.search_criteria
                )
                self.assertEqual(outcome.status, "results")
                self.assertEqual(len(outcome.offers), count)
                line_messages = service.format_outcome_messages(
                    LINE_CHANNEL, outcome
                )
                self.assertEqual(
                    [len(message.offers) for message in line_messages],
                    expected_sizes,
                )
                self.assertEqual(
                    service.format_push_messages(LINE_CHANNEL, outcome),
                    line_messages,
                )
                rendered_line_messages = [
                    render_line_message(message)
                    for message in line_messages
                ]
                self.assertEqual(
                    len(rendered_line_messages), len(expected_sizes)
                )
                self.assertTrue(
                    all(
                        len(payload["quickReply"]["items"]) == 2
                        for payload in rendered_line_messages
                    )
                )
                telegram_messages = service.format_outcome_messages(
                    TELEGRAM_CHANNEL, outcome
                )
                self.assertEqual(
                    [len(message.offers) for message in telegram_messages],
                    expected_sizes,
                )
                self.assertEqual(
                    service.format_push_messages(TELEGRAM_CHANNEL, outcome),
                    telegram_messages,
                )
                payloads = message_payloads(telegram_messages)
                self.assertEqual(len(payloads), len(expected_sizes))
                for payload, size in zip(payloads, expected_sizes):
                    self.assertEqual(payload["parse_mode"], "HTML")
                    self.assertLessEqual(len(str(payload["text"])), 4096)
                    self.assertEqual(
                        str(payload["text"]).count("✈️ 低價機票提醒"), size
                    )
                flat_prices = [
                    offer.total_price_twd
                    for message in line_messages
                    for offer in message.offers
                ]
                self.assertEqual(
                    flat_prices, list(range(10000, 10000 + count))
                )

    async def test_AC_A14_all_failure_query_and_daily_push_for_line_and_telegram(
        self,
    ) -> None:
        class ErrorProvider:
            configured = True

            def __init__(self) -> None:
                self.plans = []
                self.calls = 0

            async def search(self, criteria, *, now, max_stops: int | None = None):
                self.plans.append(criteria)
                self.calls += 1
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        status="error",
                        error_message="blocked",
                    ),
                )

        provider = ErrorProvider()
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line=line,
            telegram=telegram,
            line_user_ids=("U-a",),
            telegram_chat_ids=("123",),
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 15),
        )
        self.seed_notify("line:U-a", "telegram:123")
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 15)
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "provider_error")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "provider_error",
        )
        self.assertEqual(
            self.store.get_daily_push_state("telegram:123", NOW.date()),
            "provider_error",
        )
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])
        self.assertEqual(provider.calls, 1)

        await service.handle_immediate_query(
            ReplyTarget("q-line"), line_recipient("U-a")
        )
        self.assertEqual(provider.calls, 2)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(line.push_requests), 1)
        error_message = line.push_requests[0][1][0]
        self.assertIsInstance(error_message, StatusMessage)
        self.assertEqual(error_message.text, GLOBAL_ERROR_MESSAGE)
        self.assertNotIn("部分日期查價失敗", error_message.text)

        await service.handle_immediate_query(
            ReplyTarget("123", channel=TELEGRAM_CHANNEL),
            Recipient(TELEGRAM_CHANNEL, "123"),
        )
        self.assertEqual(provider.calls, 3)
        self.assertEqual(
            telegram.reply_requests[-1][1][0].text,
            QUERY_IN_PROGRESS_MESSAGE,
        )
        self.assertEqual(len(telegram.push_requests), 1)
        tg_payload = message_payloads(telegram.push_requests[0][1])[0]
        self.assertEqual(tg_payload["text"], GLOBAL_ERROR_MESSAGE)

    async def test_AC_A14_no_results_query_status_and_daily_no_match(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 15),
                    status="no_results",
                ),
            )
        )
        service, provider, line = self.make_service(
            provider,
            line_user_ids=("U-a",),
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 15),
        )
        self.seed_notify("line:U-a")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "no_matches")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "no_matches",
        )
        self.assertEqual(line.push_requests, [])
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        self.assertEqual(
            line.push_requests[-1][1][0].text, NO_PUSH_CONTENT_MESSAGE
        )


def dynamic_offer_provider() -> PairOfferProvider:
    return PairOfferProvider(
        lambda plan: make_offers_for(
            1,
            departure_date=plan.date_start,
            return_date=plan.date_end,
        )
    )


class CompatibilityAndCacheTests(ServiceTestsBase):
    CLOCK = datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI)

    async def test_AC_A18_different_airlines_no_shared_cache_same_criteria_shared(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
            clock=self.CLOCK,
        )
        for user_id, airlines in (
            ("line:U-a", ("BR", "CI")),
            ("line:U-b", ("CI", "BR")),
            ("line:U-c", ("BR", "JL")),
        ):
            self.store.save_user_search_settings(
                user_id,
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=airlines,
                ),
                self.CLOCK,
            )
        criteria = service.effective_criteria(
            line_recipient("U-a"), today=self.CLOCK.date()
        )
        self.assertEqual(
            service._cache_key(self.CLOCK.date(), criteria),
            (
                self.CLOCK.date(),
                "TPE",
                "FUK",
                date(2027, 2, 8),
                date(2027, 2, 21),
                ("BR", "CI"),
                None,
                "skyscanner",
            ),
        )
        await service.handle_immediate_query(
            ReplyTarget("q-a"), line_recipient("U-a")
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(provider.plans[0].airlines, ("BR", "CI"))
        pushed_a = line.push_requests[0][1]

        await service.handle_immediate_query(
            ReplyTarget("q-b"), line_recipient("U-b")
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(line.push_requests), 1)
        cached = line.reply_requests[-1][1]
        self.assertEqual(cached, pushed_a)
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 1)

        await service.handle_immediate_query(
            ReplyTarget("q-c"), line_recipient("U-c")
        )
        self.assertEqual(provider.calls, 2)
        self.assertEqual(provider.plans[1].airlines, ("BR", "JL"))
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 2)

    async def test_AC_A18_v3_sqlite_database_preserved_and_airline_override_saved(
        self,
    ) -> None:
        path = self.root / "legacy_v3.sqlite3"
        connection = sqlite3.connect(path)
        with connection:
            connection.executescript(
                """
                CREATE TABLE user_search_settings (
                    user_id TEXT PRIMARY KEY,
                    destination TEXT,
                    trip_days INTEGER,
                    date_start TEXT,
                    date_end TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE registered_recipients (
                    id INTEGER PRIMARY KEY,
                    channel TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    registered_at TEXT NOT NULL,
                    UNIQUE(channel, user_id)
                );
                PRAGMA user_version = 3;
                """
            )
            connection.execute(
                "INSERT INTO user_search_settings "
                "(user_id, destination, trip_days, date_start, date_end, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "line:U-legacy",
                    "KIX",
                    8,
                    "2027-02-08",
                    "2027-02-21",
                    self.CLOCK.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO registered_recipients(channel, user_id, registered_at) "
                "VALUES (?, ?, ?)",
                ("line", "U-legacy", self.CLOCK.isoformat()),
            )
            connection.execute(
                "INSERT INTO registered_recipients(channel, user_id, registered_at) "
                "VALUES (?, ?, ?)",
                ("telegram", "999", self.CLOCK.isoformat()),
            )
        connection.close()

        settings = make_settings(self.root)
        provider = AirlineFilteringProvider(
            (
                ("BR", "長榮航空", 13000),
                ("CI", "中華航空", 12000),
                ("JL", "日本航空", 14000),
            )
        )
        line = FakeLineClient()
        store = NotificationStore(path)
        try:
            self.assertEqual(
                int(
                    store._connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0]
                ),
                3,
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-legacy"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
            )
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-legacy"), ("telegram", "999")),
            )
            service = TravelBotService(
                settings,
                provider,  # type: ignore[arg-type]
                line_router(line),
                store,
                clock=lambda: self.CLOCK,
            )
            criteria = service.effective_criteria(
                line_recipient("U-legacy")
            )
            self.assertEqual(criteria.destination, "KIX")
            self.assertEqual(criteria.date_start, date(2027, 2, 8))
            self.assertEqual(criteria.date_end, date(2027, 2, 21))
            self.assertEqual(criteria.airlines, ())

            await service.handle_immediate_query(
                ReplyTarget("q1"), line_recipient("U-legacy")
            )
            self.assertEqual(provider.plans[0].destination, "KIX")
            self.assertEqual(provider.plans[0].date_start, date(2027, 2, 8))
            self.assertEqual(provider.plans[0].date_end, date(2027, 2, 21))
            self.assertEqual(provider.plans[0].airlines, ())
            self.assertIn(
                "回程 2027-02-21",
                message_text_content(line.push_requests[0][1][0]),
            )

            store.save_user_search_settings(
                "line:U-legacy",
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=("BR", "CI"),
                ),
                self.CLOCK,
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-legacy"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=("BR", "CI"),
                ),
            )
        finally:
            store.close()

        reopened = NotificationStore(path)
        try:
            self.assertEqual(
                int(
                    reopened._connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0]
                ),
                3,
            )
            self.assertEqual(
                reopened.list_recipients(),
                (("line", "U-legacy"), ("telegram", "999")),
            )
            self.assertEqual(
                reopened.get_user_search_settings("line:U-legacy"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                    airlines=("BR", "CI"),
                ),
            )
            # Upgrading a legacy v3 database must default notify settings
            # to off for every registered recipient: no surprise pushes
            # after migration and the shared settings page can enable them.
            for key in ("line:U-legacy", "telegram:999"):
                self.assertEqual(
                    reopened.get_notify_setting(key), UserNotifySettings()
                )
        finally:
            reopened.close()


class MaxStopsSearchTests(ServiceTestsBase):
    async def test_AC1_AC2_default_unrestricted_single_call_and_cache(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(stops=0),),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        outcome = await service.search(
            manual=True, criteria=self.search_criteria
        )
        self.assertEqual(outcome.status, "results")
        self.assertEqual(outcome.offers[0].stops, 0)
        self.assertEqual(provider.max_stops_calls, [None])
        self.assertEqual(provider.plans[0].max_stops, None)
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(
            self.store.recent_search_count(
                NOW, service.settings.rate_limit.window_minutes
            ),
            1,
        )
        again = await service.search(
            manual=True, criteria=self.search_criteria
        )
        self.assertIs(again, outcome)
        self.assertEqual(provider.max_stops_calls, [None])
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_AC1_AC3_max_stops_zero_no_results_has_no_fallback(self) -> None:
        no_results = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 13),
                status="no_results",
            ),
        )
        provider = FakeFlightProvider(
            results_by_max_stops={
                0: no_results,
                None: (
                    make_date_result(
                        date(2027, 2, 8),
                        return_date=date(2027, 2, 13),
                        offers=(make_offer(stops=1),),
                    ),
                ),
            }
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=2,
        )
        criteria = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=(),
            max_stops=0,
        )
        outcome = await service.search(manual=True, criteria=criteria)
        self.assertEqual(outcome.status, "no_results")
        self.assertEqual(provider.max_stops_calls, [0])
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(
            self.store.recent_search_count(
                NOW, service.settings.rate_limit.window_minutes
            ),
            1,
        )
        # Repeated no_results is not cached and still makes only that one call.
        again = await service.search(manual=True, criteria=criteria)
        self.assertEqual(again.status, "no_results")
        self.assertEqual(provider.max_stops_calls, [0, 0])
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_AC1_AC3_provider_error_single_call_no_retry(self) -> None:
        provider = FakeFlightProvider(error=RuntimeError("blocked"))
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        criteria = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=(),
            max_stops=1,
        )
        outcome = await service.search(manual=True, criteria=criteria)
        self.assertEqual(outcome.status, "error")
        self.assertEqual(provider.max_stops_calls, [1])
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_AC3_AC9_max_stops_values_are_distinct_cache_keys(self) -> None:
        results_by_stops = {
            None: (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(stops=2, total_price_twd=10000),),
                ),
            ),
            0: (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(stops=0, total_price_twd=11000),),
                ),
            ),
            1: (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(stops=1, total_price_twd=12000),),
                ),
            ),
            2: (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(stops=2, total_price_twd=13000),),
                ),
            ),
        }
        provider = FakeFlightProvider(results_by_max_stops=results_by_stops)
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        for max_stops in (None, 0, 1, 2):
            criteria = SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=(),
                max_stops=max_stops,
            )
            outcome = await service.search(manual=True, criteria=criteria)
            self.assertEqual(outcome.status, "results")
            self.assertEqual(provider.plans[-1].max_stops, max_stops)
        self.assertEqual(provider.max_stops_calls, [None, 0, 1, 2])
        self.assertEqual(self.store.search_count(NOW.date()), 4)
        # Repeat of an already cached max_stops does not add a provider call.
        cached = await service.search(
            manual=True,
            criteria=SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=(),
                max_stops=1,
            ),
        )
        self.assertEqual(cached.status, "results")
        self.assertEqual(provider.max_stops_calls, [None, 0, 1, 2])
        self.assertEqual(self.store.search_count(NOW.date()), 4)

    async def test_AC1_AC5_quota_and_rate_limit_precheck_without_extra_calls(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(),),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=1,
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        first = await service.search(
            manual=True, criteria=self.search_criteria
        )
        self.assertEqual(first.status, "results")
        other = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("CI",),
            max_stops=0,
        )
        limited = await service.search(manual=True, criteria=other)
        self.assertIn(limited.status, {"rate_limited", "quota_exhausted"})
        self.assertEqual(provider.max_stops_calls, [None])
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(
            self.store.recent_search_count(
                NOW, service.settings.rate_limit.window_minutes
            ),
            1,
        )

    async def test_ADD2_no_post_provider_cross_midnight_retry(self) -> None:
        clock = [datetime(2026, 12, 14, 23, 59, 50, tzinfo=TAIPEI)]

        class MidnightProvider:
            configured = True

            def __init__(self) -> None:
                self.calls: list[tuple[int | None, date]] = []

            async def search(self, criteria, *, now, max_stops: int | None = None):
                self.calls.append((max_stops, now.date()))
                clock[0] = datetime(2026, 12, 15, 0, 0, 10, tzinfo=TAIPEI)
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        status="no_results",
                    ),
                )

        provider = MidnightProvider()
        service, provider, _ = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            daily_search_limit=2,
        )
        service._clock = lambda: clock[0]
        outcome = await service.search(
            manual=True, criteria=self.search_criteria
        )
        self.assertEqual(outcome.status, "no_results")
        self.assertEqual(provider.calls, [(None, date(2026, 12, 14))])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 15)), 0)

        # The outcome is not cached; the next request resolves the new day and
        # claims only the new day's quota.
        again = await service.search(
            manual=True, criteria=self.search_criteria
        )
        self.assertEqual(again.status, "no_results")
        self.assertEqual(
            provider.calls,
            [(None, date(2026, 12, 14)), (None, date(2026, 12, 15))],
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 15)), 1)

    async def test_AC6_AC7_push_messages_show_actual_transfer_counts(
        self,
    ) -> None:
        offers = (
            make_offer(stops=0, total_price_twd=15000),
            make_offer(stops=1, total_price_twd=16000),
            make_offer(stops=2, total_price_twd=17000),
        )
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=offers),)
        )
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            telegram=FakeTelegramClient(),
        )
        outcome = await service.search(
            manual=True, criteria=self.search_criteria
        )
        line_messages = service.format_push_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(line_messages), 1)
        line_rendered = json.dumps(
            render_line_message(line_messages[0]), ensure_ascii=False
        )
        self.assertNotIn("轉機 0 次", line_rendered)
        self.assertEqual(line_rendered.count("轉機 1 次"), 1)
        self.assertEqual(line_rendered.count("轉機 2 次"), 1)
        line_offers = getattr(line_messages[0], "offers", ())
        direct_rendered = json.dumps(
            render_line_message(CarouselMessage(offers=(line_offers[0],))),
            ensure_ascii=False,
        )
        self.assertNotIn("轉機", direct_rendered)

        telegram_messages = service.format_push_messages(
            TELEGRAM_CHANNEL, outcome
        )
        self.assertEqual(len(telegram_messages), 1)
        telegram_text = message_payloads(telegram_messages)[0]["text"]
        self.assertNotIn("轉機 0 次", telegram_text)
        self.assertEqual(telegram_text.count("<code>轉機 1 次</code>"), 1)
        self.assertEqual(telegram_text.count("<code>轉機 2 次</code>"), 1)

    async def test_AC6_push_codeshare_tag_still_independent(
        self,
    ) -> None:
        offer = make_offer(
            airline="全日空航空",
            airline_code="NH",
            airline_tag="承攬：長榮航空",
            stops=1,
        )
        provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(offer,)),)
        )
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            telegram=FakeTelegramClient(),
        )
        outcome = await service.search(
            manual=True, criteria=self.search_criteria
        )
        line_messages = service.format_push_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(line_messages), 1)
        line_rendered = json.dumps(
            render_line_message(line_messages[0]), ensure_ascii=False
        )
        self.assertIn("全日空航空", line_rendered)
        self.assertIn("承攬：長榮航空", line_rendered)
        self.assertIn("轉機 1 次", line_rendered)
        self.assertNotIn("（承攬：", line_rendered)

        telegram_messages = service.format_push_messages(
            TELEGRAM_CHANNEL, outcome
        )
        self.assertEqual(len(telegram_messages), 1)
        telegram_payload = message_payloads(telegram_messages)[0]
        self.assertIn("全日空航空", telegram_payload["text"])
        self.assertIn("<code>承攬：長榮航空</code>", telegram_payload["text"])
        self.assertIn("<code>轉機 1 次</code>", telegram_payload["text"])
        self.assertNotIn("（承攬：", telegram_payload["text"])

    async def test_AC5_AC8_daily_push_enforces_selected_max_stops_one_event(
        self,
    ) -> None:
        provider = FakeFlightProvider(
            results_by_max_stops={
                1: (
                    make_date_result(
                        date(2027, 2, 8),
                        return_date=date(2027, 2, 13),
                        offers=(make_offer(stops=1),),
                    ),
                ),
            }
        )
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            rate_limit_max_queries=1,
            rate_limit_window_minutes=60,
        )
        criteria = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=(),
            max_stops=1,
        )
        outcome = await service.search(
            manual=False,
            criteria=criteria,
            enforce_rate_limit=False,
        )
        self.assertEqual(outcome.status, "results")
        self.assertEqual(provider.max_stops_calls, [1])
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(
            self.store.recent_search_count(
                NOW, service.settings.rate_limit.window_minutes
            ),
            1,
        )


class PrePushRecheckStatusTests(ServiceTestsBase):
    async def test_AC6_all_skipped_group_existing_notified_partial_status(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        store = self.store

        class DisablingProvider:
            configured = True

            def __init__(self) -> None:
                self.calls = 0

            async def search(self, criteria, *, now, max_stops=None):
                self.calls += 1
                if criteria.destination == "KIX":
                    store._connection.execute(
                        "DELETE FROM user_notify_settings WHERE user_id = ?",
                        ("line:U-b",),
                    )
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        offers=(
                            make_offer(
                                departure_date=criteria.date_start,
                                return_date=criteria.date_end,
                            ),
                        ),
                    ),
                )

        provider = DisablingProvider()
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
            date_start=departure,
            date_end=return_date,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="KIX",
                date_start=departure,
                date_end=return_date,
            ),
            NOW,
        )
        self.seed_notify("line:U-a", "line:U-b")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", NOW.date()),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", NOW.date()),
            None,
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )


class PushResultLimitTests(ServiceTestsBase):
    async def test_AC2_AC3_AC7_daily_push_default_and_each_limit_shares_search(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                26,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-def", "U-05", "U-10", "U-15", "U-20", "U-25"),
            date_start=departure,
            date_end=return_date,
        )
        for user_id in ("U-def", "U-05", "U-10", "U-15", "U-20", "U-25"):
            self.store.save_user_search_settings(
                f"line:{user_id}",
                UserSearchSettings(
                    date_start=departure, date_end=return_date
                ),
                NOW,
            )
        self.seed_notify("line:U-def")
        for user_id, limit in (
            ("U-05", 5),
            ("U-10", 10),
            ("U-15", 15),
            ("U-20", 20),
            ("U-25", 25),
        ):
            self.seed_notify(f"line:{user_id}", result_limit=limit)

        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(result.matches, 25)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(
            self.store.recent_search_count(
                NOW, service.settings.rate_limit.window_minutes
            ),
            1,
        )
        by_recipient = {
            recipient: messages
            for recipient, messages in line.push_requests
        }
        for user_id, limit in (
            ("U-def", 5),
            ("U-05", 5),
            ("U-10", 10),
            ("U-15", 15),
            ("U-20", 20),
            ("U-25", 25),
        ):
            with self.subTest(user_id=user_id, limit=limit):
                messages = by_recipient[user_id]
                self.assertEqual(len(messages), limit // 5)
                self.assertEqual(
                    [len(message.offers) for message in messages],  # type: ignore[union-attr]
                    [5] * (limit // 5),
                )
                delivered = [
                    offer for message in messages for offer in message.offers  # type: ignore[union-attr]
                ]
                self.assertEqual(
                    [offer.total_price_twd for offer in delivered],
                    list(range(10000, 10000 + limit)),
                )
                self.assertEqual(
                    self.store.get_daily_push_state(
                        f"line:{user_id}", NOW.date()
                    ),
                    "notified",
                )

    async def test_AC3_daily_push_sends_available_offers_when_fewer_than_limit(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                7,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            date_start=departure,
            date_end=return_date,
        )
        self.seed_notify("line:U-a", result_limit=20)
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 7)
        messages = line.push_requests[0][1]
        self.assertEqual(
            [len(message.offers) for message in messages],  # type: ignore[union-attr]
            [5, 2],
        )
        delivered = [
            offer for message in messages for offer in message.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(
            [offer.total_price_twd for offer in delivered],
            list(range(10000, 10007)),
        )

    async def test_AC2_AC3_result_limit_limits_immediate_query_and_daily_push(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                12,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            date_start=departure,
            date_end=return_date,
        )
        self.seed_notify("line:U-a", result_limit=5)
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        pushed = line.push_requests[0][1]
        self.assertEqual(
            [len(message.offers) for message in pushed],  # type: ignore[union-attr]
            [5],
        )
        delivered = [
            offer for message in pushed for offer in message.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(
            [offer.total_price_twd for offer in delivered],
            list(range(10000, 10005)),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 5)
        daily = line.push_requests[1][1]
        self.assertEqual(len(daily), 1)
        self.assertEqual([len(m.offers) for m in daily], [5])
        self.assertEqual(provider.calls, 1)

    async def test_AC2_immediate_query_uses_larger_result_limit_from_cache(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        provider = PairOfferProvider(
            lambda plan: make_offers_for(
                12,
                departure_date=plan.date_start,
                return_date=plan.date_end,
            )
        )
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            date_start=departure,
            date_end=return_date,
        )
        self.seed_notify("line:U-a", result_limit=10)
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        pushed = line.push_requests[0][1]
        self.assertEqual(
            [len(message.offers) for message in pushed],  # type: ignore[union-attr]
            [5, 5],
        )
        # A cache hit (precheck path) applies the same personal limit.
        replies_before = len(line.reply_requests)
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-a")
        )
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        self.assertEqual(line.reply_requests[-1][1], pushed)
        self.assertEqual(provider.calls, 1)

    async def test_AC2_immediate_query_result_limit_updated_during_search(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        store = self.store

        class UpdatingProvider:
            configured = True

            async def search(self, criteria, *, now, max_stops=None):
                store._connection.execute(
                    "UPDATE user_push_settings SET result_limit = 10 "
                    "WHERE user_id = ?",
                    ("line:U-a",),
                )
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        offers=make_offers_for(
                            20,
                            departure_date=criteria.date_start,
                            return_date=criteria.date_end,
                        ),
                    ),
                )

        service, _, line = self.make_service(
            UpdatingProvider(),  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            date_start=departure,
            date_end=return_date,
        )
        self.seed_notify("line:U-a", result_limit=25)
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        pushed = line.push_requests[0][1]
        self.assertEqual(
            [len(message.offers) for message in pushed],  # type: ignore[union-attr]
            [5, 5],
        )

    async def test_AC3_AC8_raw_prefix_limit_applied_before_channel_filtering(
        self,
    ) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        offers = tuple(
            make_offer(
                departure_date=departure,
                return_date=return_date,
                total_price_twd=10000 + index,
                booking_url=(
                    "https://www.google.com/travel/flights/search?tfs=oversized-"
                    + "x" * 10000
                    if index == 0
                    else f"https://www.google.com/travel/flights/search?tfs=ok-{index}"
                ),
            )
            for index in range(6)
        )
        provider = FakeFlightProvider(
            (make_date_result(departure, return_date=return_date, offers=offers),)
        )
        service, _, line = self.make_service(
            provider,
            line_user_ids=("U-a",),
            date_start=departure,
            date_end=return_date,
        )
        self.seed_notify("line:U-a", result_limit=5)
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        messages = line.push_requests[0][1]
        delivered = [
            offer for message in messages for offer in message.offers  # type: ignore[union-attr]
        ]
        self.assertEqual(
            [offer.total_price_twd for offer in delivered],
            [10001, 10002, 10003, 10004],
        )

    async def test_AC3_pre_push_recheck_uses_latest_result_limit(self) -> None:
        departure = date(2027, 2, 8)
        return_date = date(2027, 2, 13)
        store = self.store

        class UpdatingProvider:
            configured = True

            def __init__(self) -> None:
                self.calls = 0

            async def search(self, criteria, *, now, max_stops=None):
                self.calls += 1
                store._connection.execute(
                    "UPDATE user_push_settings SET result_limit = 10 "
                    "WHERE user_id = ?",
                    ("line:U-a",),
                )
                return (
                    make_date_result(
                        criteria.date_start,
                        return_date=criteria.date_end,
                        offers=make_offers_for(
                            20,
                            departure_date=criteria.date_start,
                            return_date=criteria.date_end,
                        ),
                    ),
                )

        provider = UpdatingProvider()
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a",),
            date_start=departure,
            date_end=return_date,
        )
        self.seed_notify("line:U-a", result_limit=25)
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 10)
        messages = line.push_requests[0][1]
        self.assertEqual(
            [len(message.offers) for message in messages],  # type: ignore[union-attr]
            [5, 5],
        )


class MaxStopsLoggingTests(ServiceTestsBase):
    async def test_AC9_daily_push_log_label_includes_max_stops(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.store.save_user_search_settings(
            "line:U-allowed",
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                max_stops=1,
            ),
            NOW,
        )
        self.seed_notify("line:U-allowed")
        line.fail_push_request_at = 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "delivery_error")
        messages = [record.getMessage() for record in logs.records]
        self.assertTrue(
            any("max_stops=1" in message and "push failed" in message for message in messages),
            messages,
        )

    async def test_AC5_recovery_warning_includes_max_stops(self) -> None:
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 13),
                    offers=(make_offer(),),
                ),
            )
        )
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.store.save_user_search_settings(
            "line:U-allowed",
            UserSearchSettings(
                destination="TPE",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                max_stops=2,
            ),
            NOW,
        )
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            criteria = service.effective_criteria(
                line_recipient("U-allowed"), today=NOW.date()
            )
        self.assertEqual(criteria.max_stops, 2)
        self.assertTrue(
            any("max_stops=2" in record.getMessage() for record in logs.records),
            [record.getMessage() for record in logs.records],
        )


class MaxStopsPushGroupingTests(ServiceTestsBase):
    async def test_AC9_daily_push_groups_same_minute_by_max_stops(self) -> None:
        direct_result = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 13),
                offers=(
                    make_offer(
                        airline="直飛航空",
                        airline_code="BR",
                        stops=0,
                        total_price_twd=12000,
                    ),
                ),
            ),
        )
        transfer_result = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 13),
                offers=(
                    make_offer(
                        airline="轉機航空",
                        airline_code="CI",
                        stops=1,
                        total_price_twd=11000,
                    ),
                ),
            ),
        )
        provider = FakeFlightProvider(
            results_by_max_stops={None: direct_result, 1: transfer_result}
        )
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            line_user_ids=("U-a", "U-b"),
        )
        for user_id, max_stops in (("U-a", None), ("U-b", 1)):
            self.store.save_user_search_settings(
                f"line:{user_id}",
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 13),
                    max_stops=max_stops,
                ),
                NOW,
            )
        self.seed_notify("line:U-a", "line:U-b")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.max_stops_calls, [None, 1])
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        rendered = {
            user_id: json.dumps(
                render_line_message(messages[0]), ensure_ascii=False
            )
            for user_id, messages in line.push_requests
        }
        self.assertEqual(set(rendered), {"U-a", "U-b"})
        self.assertIn("直飛航空", rendered["U-a"])
        self.assertNotIn("轉機", rendered["U-a"])
        self.assertIn("轉機航空", rendered["U-b"])
        self.assertIn("轉機 1 次", rendered["U-b"])


if __name__ == "__main__":
    unittest.main()
