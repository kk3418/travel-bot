from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    FakeTelegramClient,
    expected_line_command_quick_reply_items,
    line_recipient,
    line_router,
    make_criteria,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
)
from travelbot.bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    TELEGRAM_CHANNEL,
    Recipient,
    ReplyTarget,
    TransportRouter,
)
from travelbot.bot.commands import (
    INVALID_AIRLINE_MESSAGE,
    NOTIFY_USAGE_MESSAGE,
    TELEGRAM_COMMAND_MENU,
    TELEGRAM_NOTIFY_USAGE_MESSAGE,
    parse_slash_command,
)
from travelbot.bot.line import _message_objects
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.bot.telegram import HttpTelegramClient, message_payloads
from travelbot.criteria import SearchValidationError
from travelbot.models import (
    SearchCriteria,
    SearchOutcome,
    UserNotifySettings,
    UserSearchSettings,
)
from travelbot.service import (
    AIRLINES_ADD_PROMPT,
    AIRLINES_AT_LEAST_ONE_MESSAGE,
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
    TravelBotService,
)
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
TAIPEI = ZoneInfo("Asia/Taipei")


def make_inbound_event(
    channel: str,
    user_id: str,
    text: str = "",
    *,
    kind: str = "message",
    postback_data: str = "",
    postback_date: date | None = None,
) -> InboundEvent:
    target_key = user_id if channel == TELEGRAM_CHANNEL else f"reply-{user_id}"
    return InboundEvent(
        recipient=Recipient(channel, user_id),
        target=ReplyTarget(target_key, channel=channel),
        kind=kind,
        text=text,
        postback_data=postback_data,
        postback_date=postback_date,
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

    async def search(self, plan, *, now):
        self.plans.append(plan)
        self.calls += 1
        return (
            make_date_result(
                plan.date_start,
                return_date=plan.date_end,
                offers=self.offers_for_plan(plan),
            ),
        )


class AirlineFilteringProvider:
    """Filters candidate offers using plan.airlines, like the real provider."""

    configured = True

    def __init__(self, candidates) -> None:
        self.candidates = candidates
        self.plans = []
        self.calls = 0

    async def search(self, plan, *, now):
        self.plans.append(plan)
        self.calls += 1
        offers = tuple(
            make_offer(
                origin=plan.origin,
                destination=plan.destination,
                departure_date=plan.date_start,
                return_date=plan.date_end,
                airline=airline,
                airline_code=code,
                total_price_twd=price,
            )
            for code, airline, price in self.candidates
            if code in plan.airlines
        )
        return (
            make_date_result(
                plan.date_start,
                return_date=plan.date_end,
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
                airlines=tuple(sorted(settings.airlines)),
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
        if command.action == "query":
            await service.handle_immediate_query(target, recipient)
        else:
            await service.handle_search_command(target, recipient, command)

    def seed_notify(
        self,
        *keys: str,
        daily_time: str = "09:00",
        start_date: date | None = None,
        now: datetime | None = None,
    ) -> None:
        seed_now = now or NOW
        seed_start = start_date or seed_now.date()
        for key in keys:
            self.store.save_notify_setting(
                key, daily_time, seed_start, seed_now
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

    async def search(self, plan, *, now):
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

    async def search(self, plan, *, now):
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


class BlockingProvider:
    """Waits until released before returning, so tests can cross midnight."""

    configured = True

    def __init__(self, results: tuple) -> None:
        self.results = results
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def search(self, plan, *, now):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.results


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
        self.assertEqual(plan.departure_dates, (departure,))
        self.assertEqual(plan.return_date(departure), return_date)
        self.assertFalse(hasattr(plan, "trip_days"))
        self.assertEqual(
            plan.airlines, ("BR", "CI", "CX", "IT", "JL", "JX")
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
                target=ReplyTarget("r-new"),
                kind="message",
                text="/destination kix",
            )
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-new").destination, "KIX"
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
                [r.key for r in restarted._recipient_registry()],
                [
                    "line:U-a",
                    "line:U-b",
                    "telegram:123",
                    "telegram:456",
                ],
            )
        finally:
            reopened.close()

    async def test_AC4_unfollow_clears_pending_keeps_settings_and_refollow_appends(
        self,
    ) -> None:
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
                target=ReplyTarget("r-prompt"),
                kind="message",
                text="/destination",
            )
        )
        self.assertIn("line:U-a", service._pending_line_settings)
        reply_count = len(line.reply_requests)
        await service.handle_inbound(
            InboundEvent(
                recipient=line_recipient("U-a"),
                target=None,
                kind="unfollow",
            )
        )
        self.assertEqual(len(line.reply_requests), reply_count)
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-b"),)
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "KIX"
        )
        self.assertNotIn("line:U-a", service._pending_line_settings)

        await service.handle_inbound(
            InboundEvent(
                recipient=line_recipient("U-a"),
                target=ReplyTarget("r-follow"),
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
        await self.send_slash(service, "s1", "U-a", "/destination KIX")
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-a")
        )
        await self.send_slash(service, "s2", "U-b", "/destination NRT")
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

        # Setting/display commands are not rate-limited.
        replies_before = len(line.reply_requests)
        await self.send_slash(service, "cmd", "U-c", "/destination")
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        self.assertIn("FUK", line.reply_requests[-1][1][0].text)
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

    async def search(self, plan, *, now):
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
        self.assertEqual(provider.plans, [])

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

    async def search(self, plan, *, now):
        self.calls += 1
        self.plans.append(plan)
        return self.behavior(plan)


class GatedPlanProvider:
    configured = True

    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.plans = []
        self.calls = 0
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def search(self, plan, *, now):
        self.calls += 1
        self.plans.append(plan)
        if self.calls == 1:
            self.first_started.set()
            await self.release_first.wait()
        return self.behavior(plan)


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
    return tuple(
        make_date_result(
            departure_date,
            return_date=plan.return_date(departure_date),
            offers=(
                make_offer(
                    origin=plan.origin,
                    destination=plan.destination,
                    departure_date=departure_date,
                    return_date=plan.return_date(departure_date),
                    airline=f"航空公司 {airline_code}",
                    airline_code=airline_code,
                ),
            ),
        )
        for departure_date in plan.departure_dates
    )


class SearchSettingsPersonalizationTests(ServiceTestsBase):
    async def test_AC1_AC2_set_get_and_reset_settings_without_searching(
        self,
    ) -> None:
        service, provider, line = self.make_service()
        await self.send_slash(service, "r1", "U-a", "/destination kix")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "KIX"
        )
        self.assertIn("KIX", line.reply_requests[0][1][0].text)

        await self.send_slash(service, "r2", "U-a", "/destination")
        self.assertIn("KIX", line.reply_requests[1][1][0].text)

        # /days is retired: the slash is silently ignored and changes nothing.
        reply_count = len(line.reply_requests)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", "/days 8")
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", "/days")
        )
        self.assertEqual(len(line.reply_requests), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(destination="KIX"),
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2026, 12, 15))
        self.assertEqual(criteria.date_end, date(2026, 12, 22))

        await self.send_slash(
            service, "r5", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        settings = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 21)),
        )
        dates_reply = line.reply_requests[-1][1][0].text
        self.assertEqual(
            dates_reply,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-02-21。",
        )
        self.assertNotIn("天數", dates_reply)

        await self.send_slash(service, "r6", "U-a", "/dates")
        dates_view = line.reply_requests[-1][1][0].text
        self.assertIn("2027-02-08", dates_view)
        self.assertIn("2027-02-21", dates_view)
        self.assertNotIn("天數", dates_view)
        self.assertNotIn("共 ", dates_view)

        await self.send_slash(service, "r6b", "U-a", "/airlines toggle CI")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").airlines,
            ("BR", "CX", "IT", "JL", "JX"),
        )

        await self.send_slash(service, "r7", "U-a", "/reset")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.date_start, date(2026, 12, 15))
        self.assertEqual(criteria.date_end, date(2026, 12, 22))
        self.assertEqual(
            criteria.airlines, ("BR", "CI", "CX", "IT", "JL", "JX")
        )
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("FUK", reset_text)
        self.assertIn("2026-12-15", reset_text)
        self.assertIn("2026-12-22", reset_text)
        self.assertNotIn("天", reset_text)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC_A2b_long_date_range_persists_across_restart(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        settings = make_settings(self.root)
        line = FakeLineClient()
        first_store = NotificationStore(settings.state_path)
        try:
            first_service = TravelBotService(
                settings,
                provider,
                line_router(line),
                first_store,
                clock=lambda: NOW,
            )
            await self.send_slash(
                first_service,
                "r1",
                "U-a",
                "/dates 2027-01-01 2027-03-01",
            )
            self.assertEqual(
                first_store.get_user_search_settings("line:U-a"),
                UserSearchSettings(
                    date_start=date(2027, 1, 1),
                    date_end=date(2027, 3, 1),
                ),
            )
            reply = line.reply_requests[-1][1][0].text
            self.assertIn("2027-01-01", reply)
            self.assertIn("2027-03-01", reply)
            self.assertNotIn("14", reply)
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
            self.assertEqual(plan.departure_dates, (date(2027, 1, 1),))
            self.assertEqual(plan.date_start, date(2027, 1, 1))
            self.assertEqual(plan.date_end, date(2027, 3, 1))
            self.assertEqual(
                plan.return_date(date(2027, 1, 1)), date(2027, 3, 1)
            )
        finally:
            second_store.close()

    async def test_AC3_personalized_settings_change_plan_and_cache(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
        )
        await self.send_slash(
            service, "r0", "U-a", "/dates 2027-02-08 2027-02-15"
        )
        await self.send_slash(service, "r1", "U-a", "/destination kix")
        await self.send_slash(service, "r2", "U-a", "/airlines toggle IT")
        await self.send_slash(
            service, "r3", "U-b", "/dates 2027-02-08 2027-02-21"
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
                    ("BR", "CI", "CX", "IT", "JL", "JX"),
                ),
            ],
        )
        self.assertEqual(
            provider.plans[0].return_date(date(2027, 2, 8)),
            date(2027, 2, 15),
        )
        self.assertEqual(
            provider.plans[1].return_date(date(2027, 2, 8)),
            date(2027, 2, 21),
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
        await self.send_slash(service, "r1", "U-a", "/destination KIX")
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-a")
        )
        await self.send_slash(
            service, "r2", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        await service.handle_immediate_query(
            ReplyTarget("q3"), line_recipient("U-a")
        )
        await self.send_slash(service, "r3", "U-a", "/airlines toggle CI")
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
                    ("BR", "CI", "CX", "IT", "JL", "JX"),
                ),
                (
                    "KIX",
                    date(2026, 12, 15),
                    date(2026, 12, 22),
                    ("BR", "CI", "CX", "IT", "JL", "JX"),
                ),
                (
                    "KIX",
                    date(2027, 2, 8),
                    date(2027, 2, 21),
                    ("BR", "CI", "CX", "IT", "JL", "JX"),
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

    async def test_AC5_setting_validation_preserves_existing_settings(
        self,
    ) -> None:
        service, provider, line = self.make_service()
        await self.send_slash(service, "r1", "U-a", "/destination kix")
        await self.send_slash(
            service, "r2", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        await self.send_slash(service, "r3", "U-a", "/airlines toggle CI")
        saved = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            airlines=("BR", "CX", "IT", "JL", "JX"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"), saved
        )

        await self.send_slash(
            service, "r4", "U-a", "/dates 2027-02-21 2027-02-08"
        )
        self.assertIn(
            "出發日不得晚於回程日", line.reply_requests[-1][1][0].text
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"), saved
        )

        await self.send_slash(
            service, "r5", "U-a", "/dates 2026-12-13 2026-12-20"
        )
        self.assertIn(
            "出發日不得早於今天", line.reply_requests[-1][1][0].text
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"), saved
        )

        await self.send_slash(
            service, "r6", "U-a", "/dates 2027-02-08 2027-02-08"
        )
        same_day = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(
            (same_day.date_start, same_day.date_end),
            (date(2027, 2, 8), date(2027, 2, 8)),
        )
        self.assertEqual(
            same_day.airlines, ("BR", "CX", "IT", "JL", "JX")
        )

        await self.send_slash(service, "r7", "U-a", "/destination TPE")
        self.assertIn(
            "不得與出發地相同", line.reply_requests[-1][1][0].text
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "KIX"
        )

        await self.send_slash(service, "r8", "U-a", "/destination fuk")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "FUK"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").airlines,
            ("BR", "CX", "IT", "JL", "JX"),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC2_AC3_commands_recover_after_config_change_and_reset_clears(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            origin="KIX",
            destination="FUK",
            airlines=("BR", "JL"),
        )
        self.store.save_user_search_settings(
            "line:U-a", UserSearchSettings(destination="KIX"), NOW
        )
        await self.send_slash(service, "r1", "U-a", "/destination")
        self.assertIn("FUK", line.reply_requests[-1][1][0].text)
        await self.send_slash(
            service, "r2", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        await self.send_slash(service, "r3", "U-a", "/airlines toggle JL")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("BR",),
            ),
        )
        await service.handle_immediate_query(
            ReplyTarget("rq"), line_recipient("U-a")
        )
        plan = provider.plans[-1]
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.date_start, date(2027, 2, 8))
        self.assertEqual(plan.date_end, date(2027, 2, 21))
        self.assertEqual(plan.airlines, ("BR",))

        await self.send_slash(service, "r4", "U-a", "/reset")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("FUK", reset_text)
        self.assertIn("2026-12-15", reset_text)
        self.assertIn("2026-12-22", reset_text)
        self.assertNotIn("天", reset_text)

        provider2 = PlanAwareProvider(results_for_plan)
        service2, provider2, line2 = self.make_service(
            provider2,  # type: ignore[arg-type]
            airlines=("BR", "JL"),
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
                airlines=("JL",),
            ),
            NOW,
        )
        await self.send_slash(service2, "r5", "U-b", "/dates")
        date_text = line2.reply_requests[-1][1][0].text
        self.assertIn("2027-02-08", date_text)
        self.assertIn("2027-02-14", date_text)
        self.assertNotIn("天", date_text)
        await self.send_slash(service2, "r6", "U-b", "/destination kix")
        self.assertIn("KIX", line2.reply_requests[-1][1][0].text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
                airlines=("JL",),
            ),
        )
        await service2.handle_immediate_query(
            ReplyTarget("r8"), line_recipient("U-b")
        )
        plan = provider2.plans[-1]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.date_start, date(2027, 2, 8))
        self.assertEqual(plan.date_end, date(2027, 2, 14))
        self.assertEqual(plan.airlines, ("JL",))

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
        await self.send_slash(
            service, "r1", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        await self.send_slash(service, "r2", "U-a", "/reset")
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("2026-12-17", reset_text)
        self.assertIn("2026-12-24", reset_text)
        self.assertNotIn("天", reset_text)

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
        self.assertEqual(plan.departure_dates, (date(2026, 12, 15),))
        self.assertEqual(
            plan.return_date(date(2026, 12, 15)), date(2026, 12, 22)
        )
        self.assertIn(
            "回程 2026-12-22",
            message_text_content(line.push_requests[0][1][0]),
        )

    async def test_AC4_personal_dates_win_across_days_until_reset(self) -> None:
        service, provider, line = self.make_service()
        await self.send_slash(
            service, "r1", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        service._clock = lambda: datetime(
            2027, 1, 2, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 2, 21))
        await self.send_slash(service, "r2", "U-a", "/reset")
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("2027-01-03", reset_text)
        self.assertIn("2027-01-10", reset_text)
        self.assertNotIn("天", reset_text)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)


class GroupedDailyRunTests(ServiceTestsBase):
    async def test_AC8_daily_push_groups_by_full_effective_criteria(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
            airlines=("BR", "CI", "JL"),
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
            airlines=("BR", "CI", "JL"),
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
            return tuple(
                make_date_result(
                    departure_date,
                    return_date=plan.return_date(departure_date),
                    status="no_results",
                )
                for departure_date in plan.departure_dates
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
        class BlockingProvider:
            configured = True

            def __init__(self) -> None:
                self.plans = []
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def search(self, plan, *, now):
                self.plans.append(plan)
                if len(self.plans) == 1:
                    self.started.set()
                    await self.release.wait()
                return results_for_plan(plan)

        provider = BlockingProvider()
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

            async def search(self, plan, *, now):
                self.plans.append(plan)
                if len(self.plans) == 1:
                    self.started.set()
                    await self.release.wait()
                return results_for_plan(plan)

        provider = MidnightProvider()
        service, provider, line = self.make_service(provider)
        clock = [
            datetime(
                2026, 12, 14, 23, 59, 50, tzinfo=ZoneInfo("Asia/Taipei")
            )
        ]
        service._clock = lambda: clock[0]
        self.store.save_notify_setting(
            "line:U-allowed", "23:59", date(2026, 12, 14), clock[0]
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
            provider.plans[1].departure_dates, (date(2026, 12, 16),)
        )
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
        await self.send_slash(service, "r0", "U-a", "/airlines toggle CI")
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
                ("BR", "CI", "CX", "IT", "JL", "JX"),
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
        self.assertEqual(plan.departure_dates, (date(2026, 12, 22),))
        self.assertEqual(plan.return_date(date(2026, 12, 22)), date(2026, 12, 29))
        self.assertEqual(
            plan.airlines, ("BR", "CI", "CX", "IT", "JL", "JX")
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
        self.assertEqual(next_plan.departure_dates, (date(2026, 12, 23),))
        self.assertEqual(
            next_plan.return_date(date(2026, 12, 23)), date(2026, 12, 30)
        )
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
        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL, "U-a", "/dates 2027-01-01 2027-03-01"
            )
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
        self.assertEqual(plan.departure_dates, (date(2027, 1, 1),))
        self.assertEqual(plan.return_date(date(2027, 1, 1)), date(2027, 3, 1))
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
        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL, "U-a", "/dates 2027-01-10 2027-01-09"
            )
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "出發日不得晚於回程日。"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 0)

        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL, "U-a", "/dates 2026-12-20 2026-12-27"
            )
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "出發日不得早於今天。"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertEqual(provider.calls, 0)

        # Same-day trip starting today is allowed.
        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL, "U-a", "/dates 2026-12-21 2026-12-21"
            )
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已將出發日期設為 2026-12-21、回程日期設為 2026-12-21。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2026, 12, 21),
                date_end=date(2026, 12, 21),
            ),
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 0)

        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", "/query")
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(
            provider.plans[0].date_start, date(2026, 12, 21)
        )
        self.assertEqual(provider.plans[0].date_end, date(2026, 12, 21))
        offers = [
            offer
            for message in line.push_requests[0][1]
            for offer in message.offers
        ]
        self.assertEqual(
            {(offer.departure_date, offer.return_date) for offer in offers},
            {(date(2026, 12, 21), date(2026, 12, 21))},
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 1)

        # Today to future is also allowed.
        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL, "U-a", "/dates 2026-12-21 2026-12-25"
            )
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2026, 12, 21),
                date_end=date(2026, 12, 25),
            ),
        )

        # Invalid calendar dates are rejected and leave settings untouched.
        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL, "U-a", "/dates 2026-12-21 2026-02-30"
            )
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "日期格式需為 YYYY-MM-DD。"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(
                date_start=date(2026, 12, 21),
                date_end=date(2026, 12, 25),
            ),
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.store.search_count(date(2026, 12, 21)), 1)

        # Direct criteria validation rejects reversed/past dates before any
        # provider call or quota claim.
        for start, end in (
            (date(2026, 12, 20), date(2026, 12, 27)),
            (date(2027, 1, 10), date(2027, 1, 9)),
        ):
            with self.subTest(start=start, end=end):
                criteria = make_criteria(date_start=start, date_end=end)
                with self.assertRaises(SearchValidationError) as raised:
                    await service.search(criteria=criteria)
                self.assertEqual(raised.exception.field, "date_start")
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
            await service.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-b", "/dates")
            )
            dates_view = line.reply_requests[-1][1][0].text
            self.assertIn("2026-12-22", dates_view)
            self.assertIn("2026-12-27", dates_view)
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

            async def search(self, plan, *, now):
                self.plans.append(plan)
                if len(self.plans) == 1:
                    self.started.set()
                    await self.release.wait()
                return (
                    make_date_result(
                        plan.date_start,
                        return_date=plan.date_end,
                        offers=make_offers_for(
                            1,
                            departure_date=plan.date_start,
                            return_date=plan.date_end,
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
        self.store.save_notify_setting(
            "line:U-a", "23:59", date(2026, 12, 21), clock[0]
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


class DatesInteractiveAndCommandTests(ServiceTestsBase):
    CLOCK = datetime(2027, 1, 1, 9, 0, tzinfo=TAIPEI)

    async def _line_send(self, service, text, user="U-1"):
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, user, text)
        )

    async def _tg_send(self, service, text, user="123"):
        await service.handle_inbound(
            make_inbound_event(TELEGRAM_CHANNEL, user, text)
        )

    async def test_AC_A4_days_ignored_menus_no_days_and_reset_copy(self) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=self.CLOCK,
        )
        # /days inside a LINE pending setting cancels it silently.
        await self._line_send(service, "/destination")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertIn("line:U-1", service._pending_line_settings)
        await self._line_send(service, "/days 6")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertNotIn("line:U-1", service._pending_line_settings)
        await self._line_send(service, "KIX")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        # Same for Telegram pending settings.
        await self._tg_send(service, "/destination", "123")
        self.assertEqual(len(telegram.reply_requests), 1)
        self.assertIn("telegram:123", service._pending_telegram_settings)
        await self._tg_send(service, "/days 6", "123")
        self.assertEqual(len(telegram.reply_requests), 1)
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        await self._tg_send(service, "KIX", "123")
        self.assertEqual(len(telegram.reply_requests), 1)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

        await self._line_send(service, "/help")
        help_text = line.reply_requests[-1][1][0].text
        for token in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(token, help_text)
        self.assertIn("HH:MM", help_text)
        self.assertIn("off", help_text)
        self.assertNotIn("/days", help_text)
        self.assertNotIn("天數", help_text)
        self.assertNotIn("旅遊天數", help_text)
        self.assertIn("出發", help_text)
        self.assertIn("回程", help_text)

        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-welcome", kind="welcome")
        )
        welcome_text = line.reply_requests[-1][1][0].text
        self.assertEqual(welcome_text, help_text)
        await service.handle_inbound(
            make_inbound_event(TELEGRAM_CHANNEL, "123", kind="welcome")
        )
        telegram_welcome = telegram.reply_requests[-1][1][0].text
        self.assertEqual(telegram_welcome, help_text)
        self.assertNotIn("/days", telegram_welcome)
        self.assertIn("/airlines", telegram_welcome)

        # LINE quick reply: seven command buttons including 航空 and 推播.
        line_message = line.reply_requests[-1][1][0]
        payload = _message_objects((line_message,))[0]
        items = payload["quickReply"]["items"]
        self.assertEqual(items, expected_line_command_quick_reply_items())
        labels = [item["action"]["label"] for item in items]
        texts = [item["action"]["text"] for item in items]
        self.assertEqual(
            labels,
            [
                "指令說明",
                "立即查詢",
                "日期",
                "目的地",
                "航空",
                "推播",
                "重設",
            ],
        )
        self.assertEqual(
            texts,
            [
                "/help",
                "/query",
                "/dates",
                "/destination",
                "/airlines",
                "/notify",
                "/reset",
            ],
        )
        self.assertNotIn("天數", " ".join(labels))
        self.assertNotIn("/days", " ".join(texts))

        # Telegram setMyCommands contract (both constant and HTTP payload).
        commands = [name for name, _ in TELEGRAM_COMMAND_MENU]
        self.assertEqual(
            commands,
            [
                "start",
                "query",
                "dates",
                "destination",
                "airlines",
                "notify",
                "reset",
            ],
        )
        self.assertNotIn("days", commands)
        self.assertIn("airlines", commands)
        notify_description = dict(TELEGRAM_COMMAND_MENU)["notify"]
        self.assertIn("推播", notify_description)
        self.assertIn("HH:MM", notify_description)
        self.assertNotIn(
            "天數", " ".join(desc for _, desc in TELEGRAM_COMMAND_MENU)
        )
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True})

        http_client = HttpTelegramClient(
            "test-token", transport=httpx.MockTransport(handler)
        )
        await http_client.set_my_commands()
        await http_client.close()
        sent = json.loads(requests[0].read())
        self.assertEqual(
            [item["command"] for item in sent["commands"]], commands
        )

        # /reset clears destination/dates/airline override and notify setting.
        self.store.save_user_search_settings(
            "line:U-reset",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                airlines=("BR",),
            ),
            self.CLOCK,
        )
        self.store.save_notify_setting(
            "line:U-reset",
            "09:00",
            self.CLOCK.date(),
            self.CLOCK,
        )
        await self._line_send(service, "/reset", "U-reset")
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("FUK", reset_text)
        self.assertIn("2027-01-02", reset_text)
        self.assertIn("2027-01-09", reset_text)
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("每日推播：開啟", reset_text)
        self.assertNotIn("天", reset_text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-reset"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-reset"),
            UserNotifySettings(),
        )
        reset_criteria = service.effective_criteria(
            line_recipient("U-reset"), today=self.CLOCK.date()
        )
        self.assertEqual(reset_criteria.destination, "FUK")
        self.assertEqual(reset_criteria.date_start, date(2027, 1, 2))
        self.assertEqual(reset_criteria.date_end, date(2027, 1, 9))
        self.assertEqual(
            reset_criteria.airlines, ("BR", "CI", "CX", "IT", "JL", "JX")
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

    async def test_AC_A5_line_dates_picker_and_manual_long_range(self) -> None:
        provider = FakeFlightProvider()
        line = FakeLineClient()
        service, provider, line = self.make_service(
            provider,
            line=line,
            line_user_ids=(),
            clock=self.CLOCK,
        )
        await self._line_send(service, "/dates")
        msg = line.reply_requests[-1][1][0]
        self.assertIsInstance(msg, StatusMessage)
        self.assertIn("目前出發日期：2027-01-02", msg.text)
        self.assertIn("回程日期：2027-01-09", msg.text)
        self.assertNotIn("天數", msg.text)
        self.assertNotIn("14 天", msg.text)
        payload = _message_objects((msg,))[0]
        items = payload["quickReply"]["items"]
        self.assertEqual(len(items), 8)
        expected_items = expected_line_command_quick_reply_items()
        self.assertEqual(items[0], expected_items[0])
        self.assertEqual(items[2:], expected_items[1:])
        self.assertEqual(items[1]["action"]["type"], "datetimepicker")
        start_picker = items[1]["action"]
        self.assertEqual(start_picker["type"], "datetimepicker")
        self.assertEqual(start_picker["label"], "選擇出發日期")
        self.assertEqual(start_picker["data"], "line_settings:dates_start")
        self.assertEqual(start_picker["mode"], "date")
        self.assertEqual(start_picker["max"], "2100-12-30")
        self.assertNotIn("min", start_picker)
        self.assertIn("line:U-1", service._pending_line_settings)

        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL,
                "U-1",
                kind="postback",
                postback_data="line_settings:dates_start",
                postback_date=date(2027, 1, 1),
            )
        )
        end_msg = line.reply_requests[-1][1][0]
        self.assertEqual(
            end_msg.text,
            "出發日期：2027-01-01。\n請選擇或回覆回程日期（YYYY-MM-DD）。",
        )
        end_items = _message_objects((end_msg,))[0]["quickReply"]["items"]
        self.assertEqual(end_items[0]["action"]["label"], "指令說明")
        self.assertEqual(end_items[1]["action"]["type"], "datetimepicker")
        end_action = end_items[1]["action"]
        self.assertEqual(end_action["type"], "datetimepicker")
        self.assertEqual(end_action["label"], "選擇回程日期")
        self.assertEqual(end_action["data"], "line_settings:dates_end")
        self.assertEqual(end_action["initial"], "2027-01-01")
        self.assertEqual(end_action["min"], "2027-01-01")
        self.assertEqual(end_action["max"], "2100-12-31")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL,
                "U-1",
                kind="postback",
                postback_data="line_settings:dates_end",
                postback_date=date(2027, 3, 1),
            )
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 1, 1), date_end=date(2027, 3, 1)
            ),
        )
        self.assertNotIn("line:U-1", service._pending_line_settings)
        reply_count = len(line.reply_requests)
        await self._line_send(service, "2027-04-01")
        self.assertEqual(len(line.reply_requests), reply_count)

        # Manual input accepted for both steps, including >14-day ranges.
        self.store.clear_user_search_settings("line:U-1")
        await self._line_send(service, "/dates")
        await self._line_send(service, "2027-02-08")
        manual_end_msg = line.reply_requests[-1][1][0]
        self.assertIn("出發日期：2027-02-08。", manual_end_msg.text)
        manual_items = _message_objects((manual_end_msg,))[0][
            "quickReply"
        ]["items"]
        self.assertEqual(manual_items[0]["action"]["label"], "指令說明")
        self.assertEqual(manual_items[1]["action"]["type"], "datetimepicker")
        manual_picker = manual_items[1]["action"]
        self.assertEqual(manual_picker["min"], "2027-02-08")
        self.assertEqual(manual_picker["max"], "2100-12-31")
        await self._line_send(service, "2027-03-15")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 15)
            ),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

    async def test_AC_A5_line_dates_errors_platform_limits_and_pending_rules(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        line = FakeLineClient()
        service, provider, line = self.make_service(
            provider,
            line=line,
            line_user_ids=(),
            clock=self.CLOCK,
        )

        async def send_reply(text, user="U-1"):
            before = len(line.reply_requests)
            await self._line_send(service, text, user)
            self.assertEqual(
                len(line.reply_requests), before + 1, f"expected reply for {text!r}"
            )
            return line.reply_requests[-1][1][0]

        await send_reply("/dates")
        error = await send_reply("2027/02/08")
        self.assertEqual(error.text, "日期格式需為 YYYY-MM-DD。")
        self.assertNotIn("line:U-1", service._pending_line_settings)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        before = len(line.reply_requests)
        await self._line_send(service, "2027-01-02")
        self.assertEqual(len(line.reply_requests), before)

        await send_reply("/dates")
        await send_reply("2027-01-02")
        error = await send_reply("2027-01-01")
        self.assertEqual(error.text, "出發日不得晚於回程日。")
        self.assertNotIn("line:U-1", service._pending_line_settings)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        before = len(line.reply_requests)
        await self._line_send(service, "2027-01-10")
        self.assertEqual(len(line.reply_requests), before)

        # Past start is rejected immediately with no change and cleared pending.
        await send_reply("/dates")
        error = await send_reply("2026-12-31")
        self.assertEqual(error.text, "出發日不得早於今天。")
        self.assertNotIn("line:U-1", service._pending_line_settings)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        before = len(line.reply_requests)
        await self._line_send(service, "2027-01-02")
        self.assertEqual(len(line.reply_requests), before)

        # LINE platform picker/input range checks.
        await send_reply("/dates")
        error = await send_reply("1899-12-31")
        self.assertEqual(error.text, "日期超出可選範圍。")
        self.assertNotIn("line:U-1", service._pending_line_settings)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await send_reply("/dates")
        end_prompt = await send_reply("2100-12-30")
        self.assertIn("出發日期：2100-12-30。", end_prompt.text)
        error = await send_reply("2101-01-01")
        self.assertEqual(error.text, "日期超出可選範圍。")
        self.assertNotIn("line:U-1", service._pending_line_settings)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await send_reply("/dates")
        error = await send_reply("2100-12-31")
        self.assertEqual(error.text, "日期超出可選範圍。")
        self.assertNotIn("line:U-1", service._pending_line_settings)

        await send_reply("/dates")
        before = len(line.reply_requests)
        await service.handle_inbound(
            make_inbound_event(
                LINE_CHANNEL,
                "U-1",
                kind="postback",
                postback_data="line_settings:dates_start",
                postback_date=date(2100, 12, 31),
            )
        )
        self.assertEqual(len(line.reply_requests), before + 1)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, "日期超出可選範圍。"
        )
        self.assertNotIn("line:U-1", service._pending_line_settings)

        await send_reply("/dates")
        await send_reply("2100-12-30")
        done = await send_reply("2100-12-31")
        self.assertEqual(
            done.text,
            "已將出發日期設為 2100-12-30、回程日期設為 2100-12-31。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2100, 12, 30),
                date_end=date(2100, 12, 31),
            ),
        )
        self.store.clear_user_search_settings("line:U-1")

        # Slash cancels pending settings then runs normally (/days is silent).
        await send_reply("/dates")
        destination_reply = await send_reply("/destination kix")
        self.assertIn("KIX", destination_reply.text)
        self.assertNotIn("line:U-1", service._pending_line_settings)
        before = len(line.reply_requests)
        await self._line_send(service, "2027-01-02")
        self.assertEqual(len(line.reply_requests), before)
        settings = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(settings.destination, "KIX")
        self.assertIsNone(settings.date_start)
        self.assertIsNone(settings.date_end)

        await send_reply("/dates")
        before = len(line.reply_requests)
        await self._line_send(service, "/days")
        self.assertEqual(len(line.reply_requests), before)
        self.assertNotIn("line:U-1", service._pending_line_settings)
        await self._line_send(service, "2027-01-02")
        self.assertEqual(len(line.reply_requests), before)
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-1").date_start
        )
        self.store.clear_user_search_settings("line:U-1")

        # Pending is isolated per user.
        await send_reply("/dates", "U-A")
        before = len(line.reply_requests)
        await self._line_send(service, "2027-01-02", "U-B")
        self.assertEqual(len(line.reply_requests), before)
        await send_reply("2027-01-02", "U-A")
        before = len(line.reply_requests)
        await self._line_send(service, "2027-01-03", "U-B")
        self.assertEqual(len(line.reply_requests), before)
        await send_reply("2027-01-10", "U-A")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-A"),
            UserSearchSettings(
                date_start=date(2027, 1, 2), date_end=date(2027, 1, 10)
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-B"),
            UserSearchSettings(),
        )

        # Direct /dates accepts >14 days and bypasses LINE picker platform range.
        done = await send_reply(
            "/dates 2027-01-01 2027-03-01", "U-direct"
        )
        self.assertEqual(
            done.text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-direct"),
            UserSearchSettings(
                date_start=date(2027, 1, 1), date_end=date(2027, 3, 1)
            ),
        )
        done = await send_reply(
            "/dates 2100-12-31 2100-12-31", "U-direct"
        )
        self.assertEqual(
            done.text,
            "已將出發日期設為 2100-12-31、回程日期設為 2100-12-31。",
        )
        error = await send_reply(
            "/dates 2027-01-10 2027-01-09", "U-direct"
        )
        self.assertEqual(error.text, "出發日不得晚於回程日。")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-direct"),
            UserSearchSettings(
                date_start=date(2100, 12, 31), date_end=date(2100, 12, 31)
            ),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

    async def test_AC_A6_telegram_dates_keyboard_manual_direct_and_errors(
        self,
    ) -> None:
        provider = FakeFlightProvider()
        telegram = FakeTelegramClient()
        service, provider, _ = self.make_service(
            provider,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=self.CLOCK,
        )

        async def send_reply(text, user="123"):
            before = len(telegram.reply_requests)
            await self._tg_send(service, text, user)
            self.assertEqual(
                len(telegram.reply_requests),
                before + 1,
                f"expected reply for {text!r}",
            )
            return telegram.reply_requests[-1][1][0]

        def keyboard_texts(message):
            keyboard = message.reply_markup["keyboard"]
            return [button["text"] for row in keyboard for button in row]

        msg = await send_reply("/dates")
        self.assertIn("目前出發日期：2027-01-02（回程日期：2027-01-09）。", msg.text)
        self.assertIn("請選擇或回覆出發日期（YYYY-MM-DD）。", msg.text)
        self.assertNotIn("14 天", msg.text)
        self.assertNotIn("天數", msg.text)
        self.assertEqual(
            set(msg.reply_markup),
            {"keyboard", "one_time_keyboard", "resize_keyboard"},
        )
        self.assertTrue(msg.reply_markup["one_time_keyboard"])
        self.assertTrue(msg.reply_markup["resize_keyboard"])
        buttons = keyboard_texts(msg)
        self.assertEqual(len(buttons), 14)
        self.assertEqual(buttons[0], "2027-01-02")
        self.assertEqual(buttons[-1], "2027-01-15")
        payload = message_payloads((msg,))[0]
        self.assertEqual(payload["text"], msg.text)
        self.assertEqual(payload["reply_markup"], msg.reply_markup)
        self.assertNotIn("inline_keyboard", payload)
        self.assertIn("telegram:123", service._pending_telegram_settings)

        # Pressing a quick date button starts the end-date prompt.
        msg = await send_reply("2027-01-02")
        self.assertEqual(
            msg.text,
            "出發日期：2027-01-02。\n請選擇或回覆回程日期（YYYY-MM-DD）。",
        )
        buttons = keyboard_texts(msg)
        self.assertEqual(len(buttons), 14)
        self.assertEqual(buttons[0], "2027-01-02")
        self.assertEqual(buttons[-1], "2027-01-15")
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        # Manual end date beyond the button range and >14 days succeeds.
        msg = await send_reply("2027-03-01")
        self.assertEqual(
            msg.text,
            "已將出發日期設為 2027-01-02、回程日期設為 2027-03-01。",
        )
        self.assertEqual(msg.reply_markup, {"remove_keyboard": True})
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 1, 2), date_end=date(2027, 3, 1)
            ),
        )
        before = len(telegram.reply_requests)
        await self._tg_send(service, "2027-04-01")
        self.assertEqual(len(telegram.reply_requests), before)

        # Error paths reply, clear pending and remove the keyboard.
        await send_reply("/dates")
        error = await send_reply("2027/01/02")
        self.assertEqual(error.text, "日期格式需為 YYYY-MM-DD。")
        self.assertEqual(error.reply_markup, {"remove_keyboard": True})
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        before = len(telegram.reply_requests)
        await self._tg_send(service, "2027-01-02")
        self.assertEqual(len(telegram.reply_requests), before)

        await send_reply("/dates")
        await send_reply("2027-01-02")
        error = await send_reply("2027-01-01")
        self.assertEqual(error.text, "出發日不得晚於回程日。")
        self.assertEqual(error.reply_markup, {"remove_keyboard": True})
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 1, 2), date_end=date(2027, 3, 1)
            ),
        )

        await send_reply("/dates")
        error = await send_reply("2026-12-31")
        self.assertEqual(error.text, "出發日不得早於今天。")
        self.assertEqual(error.reply_markup, {"remove_keyboard": True})
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 1, 2), date_end=date(2027, 3, 1)
            ),
        )

        # Direct /dates command works and does not apply a platform range.
        done = await send_reply("/dates 2027-01-01 2027-03-01")
        self.assertEqual(
            done.text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(
                date_start=date(2027, 1, 1), date_end=date(2027, 3, 1)
            ),
        )
        done = await send_reply("/dates 2100-12-31 2100-12-31")
        self.assertEqual(
            done.text,
            "已將出發日期設為 2100-12-31、回程日期設為 2100-12-31。",
        )

        # Slash cancels pending; /days is silently ignored after cancelling.
        await send_reply("/dates")
        destination_reply = await send_reply("/destination kix")
        self.assertIn("KIX", destination_reply.text)
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        before = len(telegram.reply_requests)
        await self._tg_send(service, "2027-01-02")
        self.assertEqual(len(telegram.reply_requests), before)
        settings = self.store.get_user_search_settings("telegram:123")
        self.assertEqual(settings.destination, "KIX")
        self.assertEqual(settings.date_start, date(2100, 12, 31))

        await send_reply("/dates")
        before = len(telegram.reply_requests)
        await self._tg_send(service, "/days 6")
        self.assertEqual(len(telegram.reply_requests), before)
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

    async def test_AC_A5_A6_pending_restart_and_channel_user_isolation(
        self,
    ) -> None:
        settings = make_settings(self.root)
        path = self.root / "state.sqlite3"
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
                clock=lambda: self.CLOCK,
            )

            async def line_send(text, user):
                await service.handle_inbound(
                    make_inbound_event(LINE_CHANNEL, user, text)
                )

            async def tg_send(text, user):
                await service.handle_inbound(
                    make_inbound_event(TELEGRAM_CHANNEL, user, text)
                )

            # Pending is isolated per channel:user key even with the same raw id.
            await line_send("/dates", "shared")
            await tg_send("/dates", "shared")
            await line_send("2027-01-02", "shared")
            self.assertIn(
                "出發日期：2027-01-02。", line.reply_requests[-1][1][0].text
            )
            await tg_send("2027-01-03", "shared")
            self.assertIn(
                "出發日期：2027-01-03。", telegram.reply_requests[-1][1][0].text
            )
            await line_send("2027-01-10", "shared")
            await tg_send("2027-01-15", "shared")
            self.assertEqual(
                store.get_user_search_settings("line:shared"),
                UserSearchSettings(
                    date_start=date(2027, 1, 2), date_end=date(2027, 1, 10)
                ),
            )
            self.assertEqual(
                store.get_user_search_settings("telegram:shared"),
                UserSearchSettings(
                    date_start=date(2027, 1, 3), date_end=date(2027, 1, 15)
                ),
            )

            # Pending is isolated per user within a channel.
            await line_send("/dates", "U-A")
            before = len(line.reply_requests)
            await line_send("2027-01-02", "U-B")
            self.assertEqual(len(line.reply_requests), before)
            self.assertNotIn("U-B", [r[0] for r in line.reply_requests[before:]])
            await line_send("2027-01-02", "U-A")
            await line_send("2027-01-10", "U-A")
            self.assertEqual(
                store.get_user_search_settings("line:U-A"),
                UserSearchSettings(
                    date_start=date(2027, 1, 2), date_end=date(2027, 1, 10)
                ),
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-B"),
                UserSearchSettings(),
            )

            # Leave pending settings open on both channels before "restart".
            await line_send("/dates", "U-restart")
            await tg_send("/dates", "999")
            self.assertIn("line:U-restart", service._pending_line_settings)
            self.assertIn(
                "telegram:999", service._pending_telegram_settings
            )
        finally:
            store.close()

        reopened = NotificationStore(path)
        line2 = FakeLineClient()
        telegram2 = FakeTelegramClient()
        try:
            restarted = TravelBotService(
                settings,
                FakeFlightProvider(),
                TransportRouter(
                    {LINE_CHANNEL: line2, TELEGRAM_CHANNEL: telegram2}
                ),
                reopened,
                clock=lambda: self.CLOCK,
            )
            await restarted.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-restart", "2027-01-02")
            )
            self.assertEqual(line2.reply_requests, [])
            await restarted.handle_inbound(
                make_inbound_event(
                    LINE_CHANNEL,
                    "U-restart",
                    kind="postback",
                    postback_data="line_settings:dates_start",
                    postback_date=date(2027, 1, 2),
                )
            )
            self.assertEqual(line2.reply_requests, [])
            await restarted.handle_inbound(
                make_inbound_event(TELEGRAM_CHANNEL, "999", "2027-01-02")
            )
            self.assertEqual(telegram2.reply_requests, [])
            self.assertEqual(
                reopened.get_user_search_settings("line:U-restart"),
                UserSearchSettings(),
            )
            self.assertEqual(
                reopened.get_user_search_settings("telegram:999"),
                UserSearchSettings(),
            )
            self.assertEqual(
                reopened.get_user_search_settings("line:shared"),
                UserSearchSettings(
                    date_start=date(2027, 1, 2), date_end=date(2027, 1, 10)
                ),
            )
        finally:
            reopened.close()


class AirlinesSettingsTests(ServiceTestsBase):
    CLOCK = datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI)

    def _dual_service(self, *, airlines=("CI", "BR", "JL"), provider=None):
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            provider or FakeFlightProvider(),
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            airlines=airlines,
            clock=self.CLOCK,
        )
        return service, provider, line, telegram

    async def _line_send(self, service, text, user="U-1"):
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, user, text)
        )

    async def _tg_send(self, service, text, user="123"):
        await service.handle_inbound(
            make_inbound_event(TELEGRAM_CHANNEL, user, text)
        )

    async def test_AC_A7_A20_menu_toggle_custom_reset_and_isolation(
        self,
    ) -> None:
        service, provider, line, telegram = self._dual_service()
        default_body = (
            "目前航空公司：BR、CI、JL\n"
            "點選按鈕可將航空公司加入或移除（至少保留 1 家）。"
        )
        await self._line_send(service, "/airlines", "U-1")
        msg = line.reply_requests[-1][1][0]
        self.assertIsInstance(msg, StatusMessage)
        self.assertIsNotNone(msg.line_menu)
        self.assertEqual(msg.text, default_body)
        self.assertEqual(msg.line_menu.title, "航空公司設定")
        self.assertEqual(msg.line_menu.body, default_body)
        self.assertEqual(
            msg.line_menu.buttons,
            (
                ("✅ BR", "/airlines toggle BR"),
                ("✅ CI", "/airlines toggle CI"),
                ("✅ JL", "/airlines toggle JL"),
                ("新增代碼", "/airlines add"),
                ("重設", "/airlines reset"),
            ),
        )
        payload = _message_objects((msg,))[0]
        self.assertEqual(payload["type"], "flex")
        self.assertEqual(payload["altText"], default_body)
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        menu_actions = [
            item["action"]
            for item in payload["contents"]["body"]["contents"]
            if item["type"] == "button"
        ]
        self.assertEqual(
            [action["text"] for action in menu_actions],
            [
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines toggle JL",
                "/airlines add",
                "/airlines reset",
            ],
        )
        self.assertNotIn(
            "天數", json.dumps(payload, ensure_ascii=False)
        )

        await self._tg_send(service, "/airlines", "123")
        tg_msg = telegram.reply_requests[-1][1][0]
        self.assertEqual(tg_msg.text, default_body)
        self.assertEqual(
            tg_msg.reply_markup,
            {
                "keyboard": [
                    [
                        {"text": "/airlines toggle BR"},
                        {"text": "/airlines toggle CI"},
                    ],
                    [
                        {"text": "/airlines toggle JL"},
                        {"text": "/airlines add"},
                    ],
                    [{"text": "/airlines reset"}],
                ],
                "one_time_keyboard": True,
                "resize_keyboard": True,
            },
        )

        # Toggle removes CI on LINE and updates the menu; Telegram untouched.
        await self._line_send(service, "/airlines toggle CI", "U-1")
        msg = line.reply_requests[-1][1][0]
        self.assertEqual(
            msg.line_menu.body,
            "目前航空公司：BR、JL\n"
            "點選按鈕可將航空公司加入或移除（至少保留 1 家）。",
        )
        self.assertEqual(
            msg.line_menu.buttons,
            (
                ("✅ BR", "/airlines toggle BR"),
                ("⬜ CI", "/airlines toggle CI"),
                ("✅ JL", "/airlines toggle JL"),
                ("新增代碼", "/airlines add"),
                ("重設", "/airlines reset"),
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("BR", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        # Custom code 9C appears in the menu with a toggle/remove button.
        await self._line_send(service, "/airlines toggle 9c", "U-1")
        msg = line.reply_requests[-1][1][0]
        self.assertEqual(
            msg.line_menu.body,
            "目前航空公司：9C、BR、JL\n"
            "點選按鈕可將航空公司加入或移除（至少保留 1 家）。",
        )
        self.assertEqual(
            msg.line_menu.buttons,
            (
                ("✅ 9C", "/airlines toggle 9C"),
                ("✅ BR", "/airlines toggle BR"),
                ("⬜ CI", "/airlines toggle CI"),
                ("✅ JL", "/airlines toggle JL"),
                ("新增代碼", "/airlines add"),
                ("重設", "/airlines reset"),
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("9C", "BR", "JL"),
        )

        # Toggling the custom code removes it and persists.
        await self._line_send(service, "/airlines toggle 9C", "U-1")
        msg = line.reply_requests[-1][1][0]
        self.assertIn("目前航空公司：BR、JL", msg.line_menu.body)
        self.assertNotIn(
            "9C", [label for label, _ in msg.line_menu.buttons]
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("BR", "JL"),
        )

        # Telegram toggles independently (same raw id, different channel key).
        await self._tg_send(service, "/airlines toggle BR", "123")
        tg_msg = telegram.reply_requests[-1][1][0]
        self.assertIn("目前航空公司：CI、JL", tg_msg.text)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("CI", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("BR", "JL"),
        )

        # Reset restores config defaults while keeping destination/dates.
        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "JL"),
            ),
            self.CLOCK,
        )
        await self._line_send(service, "/airlines reset", "U-1")
        msg = line.reply_requests[-1][1][0]
        self.assertTrue(
            msg.line_menu.body.startswith(
                "已將航空公司清單重設為預設。\n目前航空公司：BR、CI、JL\n"
            )
        )
        self.assertTrue(msg.text.startswith("已將航空公司清單重設為預設。\n"))
        self.assertEqual(
            msg.line_menu.buttons,
            (
                ("✅ BR", "/airlines toggle BR"),
                ("✅ CI", "/airlines toggle CI"),
                ("✅ JL", "/airlines toggle JL"),
                ("新增代碼", "/airlines add"),
                ("重設", "/airlines reset"),
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=None,
            ),
        )
        criteria = service.effective_criteria(
            line_recipient("U-1"), today=self.CLOCK.date()
        )
        self.assertEqual(criteria.airlines, ("BR", "CI", "JL"))
        self.assertEqual(criteria.destination, "KIX")

        # Removing the last airline is rejected without changing settings.
        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(airlines=("BR",)),
            self.CLOCK,
        )
        await self._line_send(service, "/airlines toggle BR", "U-1")
        error = line.reply_requests[-1][1][0]
        self.assertEqual(error.text, AIRLINES_AT_LEAST_ONE_MESSAGE)
        self.assertIsNone(error.line_menu)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("BR",),
        )

        # A custom-only list also cannot be emptied.
        self.store.save_user_search_settings(
            "line:U-2",
            UserSearchSettings(airlines=("9C",)),
            self.CLOCK,
        )
        await self._line_send(service, "/airlines toggle 9C", "U-2")
        error = line.reply_requests[-1][1][0]
        self.assertEqual(error.text, AIRLINES_AT_LEAST_ONE_MESSAGE)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2").airlines,
            ("9C",),
        )

        await self._line_send(service, "/airlines toggle C", "U-2")
        error = line.reply_requests[-1][1][0]
        self.assertEqual(error.text, INVALID_AIRLINE_MESSAGE)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2").airlines,
            ("9C",),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

    async def test_AC_A8_airlines_add_flow_validation_duplicates_and_cancel(
        self,
    ) -> None:
        service, provider, line, telegram = self._dual_service()

        async def line_reply(text, user="shared"):
            before = len(line.reply_requests)
            await self._line_send(service, text, user)
            self.assertEqual(len(line.reply_requests), before + 1)
            return line.reply_requests[-1][1][0]

        async def tg_reply(text, user="123"):
            before = len(telegram.reply_requests)
            await self._tg_send(service, text, user)
            self.assertEqual(len(telegram.reply_requests), before + 1)
            return telegram.reply_requests[-1][1][0]

        prompt = await line_reply("/airlines add")
        self.assertEqual(prompt.text, AIRLINES_ADD_PROMPT)
        self.assertIsNone(prompt.line_menu)
        self.assertIsNone(prompt.reply_markup)
        added = await line_reply(" 9c ")
        self.assertTrue(
            added.text.startswith(
                "已新增航空公司 9C。\n目前航空公司：9C、BR、CI、JL\n"
            )
        )
        self.assertIn(("✅ 9C", "/airlines toggle 9C"), added.line_menu.buttons)
        self.assertEqual(
            self.store.get_user_search_settings("line:shared").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # Duplicate additions do not duplicate the code or change the list.
        await line_reply("/airlines add")
        duplicate = await line_reply(" ci ")
        self.assertTrue(
            duplicate.text.startswith(
                "航空公司 CI 已在清單中。\n目前航空公司：9C、BR、CI、JL\n"
            )
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:shared").airlines,
            ("9C", "BR", "CI", "JL"),
        )

        # Adding an existing default code on a fresh user must not pin a
        # personal override (so future config airline defaults still apply).
        await line_reply("/airlines add", "fresh")
        fresh_duplicate = await line_reply("ci", "fresh")
        self.assertTrue(
            fresh_duplicate.text.startswith("航空公司 CI 已在清單中。\n")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:fresh"),
            UserSearchSettings(),
        )
        await self._tg_send(service, "/airlines add", "fresh-tg")
        await self._tg_send(service, "br", "fresh-tg")
        self.assertTrue(
            telegram.replies[-1][1].text.startswith("航空公司 BR 已在清單中。\n")
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:fresh-tg"),
            UserSearchSettings(),
        )

        # Invalid codes reply with a readable error, clear pending, keep list.
        for raw in ("C", "C1X", "!!", "福岡", "長榮航空"):
            with self.subTest(raw=raw):
                await line_reply("/airlines add", "U-2")
                error = await line_reply(raw, "U-2")
                self.assertEqual(error.text, "航空公司代碼需為 2 碼英數。")
                self.assertIsNone(error.line_menu)
                self.assertNotIn("line:U-2", service._pending_line_settings)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-2"),
                    UserSearchSettings(),
                )
                before = len(line.reply_requests)
                await self._line_send(service, "HO", "U-2")
                self.assertEqual(len(line.reply_requests), before)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-2"),
                    UserSearchSettings(),
                )

        # Pending is per channel:user: Telegram plain text cannot complete a
        # LINE add pending (and vice versa).
        await line_reply("/airlines add", "iso")
        before = len(telegram.reply_requests)
        await self._tg_send(service, "HO", "iso")
        self.assertEqual(len(telegram.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:iso"),
            UserSearchSettings(),
        )
        added = await line_reply("ho", "iso")
        self.assertIn("已新增航空公司 HO。", added.text)
        self.assertIn("目前航空公司：BR、CI、HO、JL", added.text)
        self.assertEqual(
            self.store.get_user_search_settings("line:iso").airlines,
            ("BR", "CI", "HO", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:iso"),
            UserSearchSettings(),
        )

        # Telegram add flow with ForceReply prompt and ReplyKeyboard menu.
        prompt = await tg_reply("/airlines add", "123")
        self.assertEqual(prompt.text, AIRLINES_ADD_PROMPT)
        self.assertEqual(
            prompt.reply_markup,
            {
                "force_reply": True,
                "input_field_placeholder": "2碼航空代碼，例如 CI",
            },
        )
        tg_added = await tg_reply("ho", "123")
        self.assertIn("已新增航空公司 HO。", tg_added.text)
        self.assertIn("目前航空公司：BR、CI、HO、JL", tg_added.text)
        flat_buttons = [
            button["text"]
            for row in tg_added.reply_markup["keyboard"]
            for button in row
        ]
        self.assertIn("/airlines toggle HO", flat_buttons)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123").airlines,
            ("BR", "CI", "HO", "JL"),
        )

        # Pending is isolated per LINE user too.
        await line_reply("/airlines add", "U-a")
        before = len(line.reply_requests)
        await self._line_send(service, "9C", "U-b")
        self.assertEqual(len(line.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(),
        )
        await line_reply("9c", "U-a")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").airlines,
            ("9C", "BR", "CI", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(),
        )

        # A slash cancels add pending and then runs normally.
        await line_reply("/airlines add", "U-cancel")
        before = len(line.reply_requests)
        await self._line_send(service, "/days", "U-cancel")
        self.assertEqual(len(line.reply_requests), before)
        self.assertNotIn("line:U-cancel", service._pending_line_settings)
        before = len(line.reply_requests)
        await self._line_send(service, "HO", "U-cancel")
        self.assertEqual(len(line.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-cancel"),
            UserSearchSettings(),
        )

        await line_reply("/airlines add", "U-cancel")
        menu = await line_reply("/airlines toggle JL", "U-cancel")
        self.assertIn("目前航空公司：BR、CI", menu.line_menu.body)
        self.assertNotIn("line:U-cancel", service._pending_line_settings)
        before = len(line.reply_requests)
        await self._line_send(service, "HO", "U-cancel")
        self.assertEqual(len(line.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-cancel").airlines,
            ("BR", "CI"),
        )

        await tg_reply("/airlines add", "123")
        reset = await tg_reply("/airlines reset", "123")
        self.assertIn("已將航空公司清單重設為預設。", reset.text)
        self.assertNotIn("telegram:123", service._pending_telegram_settings)
        before = len(telegram.reply_requests)
        await self._tg_send(service, "HO", "123")
        self.assertEqual(len(telegram.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 0)

    async def test_AC_A7_A8_A20_airlines_persist_restart_and_clear_pending(
        self,
    ) -> None:
        settings = make_settings(self.root, airlines=("CI", "BR", "JL"))
        path = self.root / "state.sqlite3"
        store = NotificationStore(path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                settings,
                FakeFlightProvider(),
                line_router(line),
                store,
                clock=lambda: self.CLOCK,
            )
            await service.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "/airlines toggle BR")
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-p").airlines,
                ("CI", "JL"),
            )
            await service.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "/airlines add")
            )
            await service.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "9c")
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-p").airlines,
                ("9C", "CI", "JL"),
            )
        finally:
            store.close()

        reopened = NotificationStore(path)
        line2 = FakeLineClient()
        try:
            service2 = TravelBotService(
                settings,
                FakeFlightProvider(),
                line_router(line2),
                reopened,
                clock=lambda: self.CLOCK,
            )
            criteria = service2.effective_criteria(line_recipient("U-p"))
            self.assertEqual(criteria.airlines, ("9C", "CI", "JL"))
            await service2.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "/airlines")
            )
            msg = line2.reply_requests[-1][1][0]
            self.assertEqual(
                msg.line_menu.body.splitlines()[0],
                "目前航空公司：9C、CI、JL",
            )
            self.assertEqual(
                msg.line_menu.buttons,
                (
                    ("✅ 9C", "/airlines toggle 9C"),
                    ("⬜ BR", "/airlines toggle BR"),
                    ("✅ CI", "/airlines toggle CI"),
                    ("✅ JL", "/airlines toggle JL"),
                    ("新增代碼", "/airlines add"),
                    ("重設", "/airlines reset"),
                ),
            )
            # Start an add pending then discard this service instance; a fresh
            # service on the reopened DB must not inherit the pending state.
            await service2.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "/airlines add")
            )
            self.assertIn("line:U-p", service2._pending_line_settings)
        finally:
            reopened.close()

        reopened2 = NotificationStore(path)
        line3 = FakeLineClient()
        try:
            service3 = TravelBotService(
                settings,
                FakeFlightProvider(),
                line_router(line3),
                reopened2,
                clock=lambda: self.CLOCK,
            )
            await service3.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "HO")
            )
            self.assertEqual(line3.reply_requests, [])
            self.assertEqual(
                reopened2.get_user_search_settings("line:U-p").airlines,
                ("9C", "CI", "JL"),
            )
            await service3.handle_inbound(
                make_inbound_event(LINE_CHANNEL, "U-p", "/airlines toggle 9C")
            )
            msg = line3.reply_requests[-1][1][0]
            self.assertEqual(
                msg.line_menu.body.splitlines()[0],
                "目前航空公司：CI、JL",
            )
            self.assertNotIn(
                "9C", [label for label, _ in msg.line_menu.buttons]
            )
            self.assertEqual(
                reopened2.get_user_search_settings("line:U-p").airlines,
                ("CI", "JL"),
            )
        finally:
            reopened2.close()

        reopened3 = NotificationStore(path)
        try:
            self.assertEqual(
                reopened3.get_user_search_settings("line:U-p").airlines,
                ("CI", "JL"),
            )
        finally:
            reopened3.close()

    async def test_AC_A9_custom_airlines_filter_query_daily_push_and_reset(
        self,
    ) -> None:
        candidates = (
            ("CI", "中華航空", 12000),
            ("BR", "長榮航空", 13000),
            ("JL", "日本航空", 14000),
        )
        leads_provider = AirlineFilteringProvider(candidates)
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            leads_provider,  # type: ignore[arg-type]
            line=line,
            telegram=telegram,
            line_user_ids=(),
            airlines=("BR", "CI", "JL"),
            clock=self.CLOCK,
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-u", "/airlines toggle BR")
        )
        await service.handle_immediate_query(
            ReplyTarget("q1"), line_recipient("U-u")
        )
        self.assertEqual(provider.plans[0].airlines, ("CI", "JL"))
        self.assertEqual(len(line.push_requests), 1)
        pushed = line.push_requests[0][1]
        offers = [
            offer for message in pushed for offer in message.offers
        ]
        self.assertEqual({offer.airline_code for offer in offers}, {"CI", "JL"})
        content = message_text_content(pushed[0])
        self.assertIn("中華航空", content)
        self.assertIn("日本航空", content)
        self.assertNotIn("長榮航空", content)
        self.assertEqual(self.store.search_count(self.CLOCK.date()), 1)

        # The same filtered outcome renders the same filtered offers on Telegram.
        outcome = await service.search(
            manual=True,
            criteria=service.effective_criteria(
                line_recipient("U-u"), today=self.CLOCK.date()
            ),
        )
        self.assertEqual(provider.calls, 1)
        tg_payloads = message_payloads(
            service.format_outcome_messages(TELEGRAM_CHANNEL, outcome)
        )
        self.assertEqual(len(tg_payloads), 1)
        tg_text = str(tg_payloads[0]["text"])
        self.assertIn("中華航空", tg_text)
        self.assertIn("日本航空", tg_text)
        self.assertNotIn("長榮航空", tg_text)

        # Daily push uses the same per-user criteria and filters candidates.
        self.store.close()
        self.store = NotificationStore(":memory:")
        daily_provider = AirlineFilteringProvider(candidates)
        line2 = FakeLineClient()
        service2, provider2, line2 = self.make_service(
            daily_provider,  # type: ignore[arg-type]
            line=line2,
            line_user_ids=("U-daily",),
            airlines=("BR", "CI", "JL"),
            clock=self.CLOCK,
        )
        self.store.save_user_search_settings(
            "line:U-daily",
            UserSearchSettings(airlines=("CI", "JL")),
            self.CLOCK,
        )
        self.store.save_notify_setting(
            "line:U-daily", "09:00", self.CLOCK.date(), self.CLOCK
        )
        result = await service2.run_daily_search(self.CLOCK)
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider2.plans[0].airlines, ("CI", "JL"))
        daily_pushed = line2.push_requests[0][1]
        daily_offers = [
            offer for message in daily_pushed for offer in message.offers
        ]
        self.assertEqual(
            {offer.airline_code for offer in daily_offers}, {"CI", "JL"}
        )
        self.assertNotIn(
            "長榮航空", message_text_content(daily_pushed[0])
        )

        # /reset restores config airlines; next query includes all config codes.
        await service2.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-daily", "/reset")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-daily"),
            UserSearchSettings(),
        )
        self.assertEqual(
            service2.effective_criteria(
                line_recipient("U-daily"), today=self.CLOCK.date()
            ).airlines,
            ("BR", "CI", "JL"),
        )
        await service2.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-daily")
        )
        self.assertEqual(
            provider2.plans[-1].airlines, ("BR", "CI", "JL")
        )
        reset_pushed = line2.push_requests[-1][1]
        reset_offers = [
            offer for message in reset_pushed for offer in message.offers
        ]
        self.assertEqual(
            {offer.airline_code for offer in reset_offers},
            {"BR", "CI", "JL"},
        )
        self.assertIn("長榮航空", message_text_content(reset_pushed[0]))
        self.assertEqual(
            service2.default_criteria_for_day(today=self.CLOCK.date()).airlines,
            ("BR", "CI", "JL"),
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
        self.seed_notify("line:U-a")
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
        self.assertEqual(len(pushed), 4)
        self.assertTrue(all(isinstance(m, CarouselMessage) for m in pushed))
        self.assertEqual([len(m.offers) for m in pushed], [5, 5, 5, 5])
        flattened = [offer for m in pushed for offer in m.offers]
        self.assertEqual(
            [offer.total_price_twd for offer in flattened],
            list(range(10000, 10020)),
        )
        self.assertTrue(
            all(
                (offer.departure_date, offer.return_date)
                == (date(2027, 2, 8), date(2027, 2, 15))
                for offer in flattened
            )
        )
        rendered = _message_objects(pushed)
        self.assertEqual(len(rendered), 4)
        for page_index, (message, payload) in enumerate(zip(pushed, rendered)):
            self.assertEqual(payload["type"], "flex")
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )
            lowest = 10000 + page_index * 5
            self.assertIn(
                f"TPE ⇄ FUK 低價機票提醒：5 筆，最低 NT${lowest:,}",
                payload["altText"],
            )
            content = message_text_content(message)
            self.assertNotIn("部分日期查價失敗", content)
            self.assertNotIn("⚠️", content)

        # Cache hit replies directly with the same four split messages.
        replies_before = len(line.reply_requests)
        await service.handle_immediate_query(
            ReplyTarget("q2"), line_recipient("U-a")
        )
        self.assertEqual(len(line.reply_requests), replies_before + 1)
        cached = line.reply_requests[-1][1]
        self.assertEqual(cached, pushed)
        self.assertEqual([len(m.offers) for m in cached], [5, 5, 5, 5])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(line.push_requests), 1)

        # Daily push reuses the same cache/top-20 composition.
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(line.push_requests[1][1], pushed)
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
        self.seed_notify("telegram:123")
        recipient = Recipient(TELEGRAM_CHANNEL, "123")
        target = ReplyTarget("123", channel=TELEGRAM_CHANNEL)
        await service.handle_immediate_query(target, recipient)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(
            telegram.reply_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(telegram.push_requests), 1)
        pushed = telegram.push_requests[0][1]
        self.assertEqual(len(pushed), 4)
        self.assertEqual([len(m.offers) for m in pushed], [5, 5, 5, 5])
        flattened = [offer for m in pushed for offer in m.offers]
        self.assertEqual(
            [offer.total_price_twd for offer in flattened],
            list(range(10000, 10020)),
        )
        payloads = message_payloads(pushed)
        self.assertEqual(len(payloads), 4)
        for payload, message in zip(payloads, pushed):
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertNotIn("reply_markup", payload)
            text = str(payload["text"])
            self.assertLessEqual(len(text), 4096)
            self.assertEqual(text.count("✈️ 低價機票提醒"), 5)
            self.assertIn("<a href=", text)
            self.assertIn("<blockquote expandable>", text)
            self.assertNotIn("部分日期查價失敗", text)
            self.assertNotIn("⚠️", text)
            self.assertEqual(len(message.offers), 5)

        # Cache hit replies directly with the same four split messages.
        replies_before = len(telegram.reply_requests)
        await service.handle_immediate_query(target, recipient)
        self.assertEqual(len(telegram.reply_requests), replies_before + 1)
        cached = telegram.reply_requests[-1][1]
        self.assertEqual(cached, pushed)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(telegram.push_requests), 1)

        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(telegram.push_requests), 2)
        self.assertEqual(telegram.push_requests[1][1], pushed)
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
                self.assertEqual(len(_message_objects(line_messages)), len(expected_sizes))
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

            async def search(self, plan, *, now):
                self.plans.append(plan)
                self.calls += 1
                return (
                    make_date_result(
                        plan.date_start,
                        return_date=plan.date_end,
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


class NotifyCommandTests(ServiceTestsBase):
    CLOCK = datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)

    async def test_AC_B1_default_daily_push_off_for_new_and_existing_recipients(
        self,
    ) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=self.CLOCK,
        )
        self.store.register_recipient(LINE_CHANNEL, "U-old", self.CLOCK)
        self.store.save_user_search_settings(
            "line:U-old",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
            ),
            self.CLOCK,
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-new", kind="welcome")
        )
        await service.handle_inbound(
            make_inbound_event(TELEGRAM_CHANNEL, "123", kind="welcome")
        )
        for moment in (
            datetime(2026, 12, 14, 0, 0, tzinfo=TAIPEI),
            self.CLOCK,
            datetime(2026, 12, 14, 21, 30, tzinfo=TAIPEI),
        ):
            result = await service.run_daily_search(moment)
            self.assertEqual(result.status, "no_due_users")
        tick = await service.tick_due_notifications(
            datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        )
        self.assertEqual(tick.status, "no_due_users")
        await self.drain_background_tasks(service)
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.store.recent_search_count(self.CLOCK, 60), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(
            self.store.list_recipients(),
            (
                ("line", "U-old"),
                ("line", "U-new"),
                ("telegram", "123"),
            ),
        )
        for key in ("line:U-old", "line:U-new", "telegram:123"):
            self.assertEqual(
                self.store.get_notify_setting(key), UserNotifySettings()
            )
            self.assertIsNone(
                self.store.get_daily_push_state(key, date(2026, 12, 14))
            )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-old", "/notify"
            ),
            "目前每日推播：關閉",
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-new", "/notify"
            ),
            "目前每日推播：關閉",
        )
        self.assertEqual(
            await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, "123", "/notify@bot"
            ),
            "目前每日推播：關閉",
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-old"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
            ),
        )

    async def test_AC_B2_notify_set_get_update_off_line_and_telegram(
        self,
    ) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=self.CLOCK,
        )

        async def line_cmd(user: str, text: str) -> str:
            return await self.send_command(
                service, line, LINE_CHANNEL, user, text
            )

        async def tg_cmd(user: str, text: str) -> str:
            return await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, user, text
            )

        self.assertEqual(
            await line_cmd("U-a", "/notify"), "目前每日推播：關閉"
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify 09:00"),
            "已開啟每日推播：每日 09:00。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify"),
            "目前每日推播：開啟（每日 09:00）",
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify 21:30"),
            "已開啟每日推播：每日 21:30。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify"),
            "目前每日推播：開啟（每日 21:30）",
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify off"), "已關閉每日推播。"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"), UserNotifySettings()
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify"), "目前每日推播：關閉"
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify 00:00"),
            "已開啟每日推播：每日 00:00。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="00:00",
                start_date=date(2026, 12, 15),
            ),
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify off"), "已關閉每日推播。"
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify 23:59"),
            "已開啟每日推播：每日 23:59。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="23:59",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await line_cmd("U-a", "/notify off"), "已關閉每日推播。"
        )

        self.assertEqual(
            await tg_cmd("123", "/notify@mybot"), "目前每日推播：關閉"
        )
        self.assertEqual(
            await tg_cmd("123", "/notify@mybot 09:15"),
            "已開啟每日推播：每日 09:15。",
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:15",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await tg_cmd("123", "/notify@mybot"),
            "目前每日推播：開啟（每日 09:15）",
        )
        self.assertEqual(
            await tg_cmd("123", "/notify@mybot off"),
            "已關閉每日推播。",
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        self.assertEqual(
            await tg_cmd("123", "/notify@mybot"), "目前每日推播：關閉"
        )

        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.store.recent_search_count(self.CLOCK, 60), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])

    async def test_AC_B2_line_telegram_and_user_settings_are_isolated(
        self,
    ) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=self.CLOCK,
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "shared", "/notify 09:00"
            ),
            "已開啟每日推播：每日 09:00。",
        )
        self.assertEqual(
            await self.send_command(
                service,
                telegram,
                TELEGRAM_CHANNEL,
                "shared",
                "/notify@mybot 21:30",
            ),
            "已開啟每日推播：每日 21:30。",
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-other", "/notify 08:30"
            ),
            "已開啟每日推播：每日 08:30。",
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "shared", "/notify"
            ),
            "目前每日推播：開啟（每日 09:00）",
        )
        self.assertEqual(
            await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, "shared", "/notify@mybot"
            ),
            "目前每日推播：開啟（每日 21:30）",
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-other", "/notify"
            ),
            "目前每日推播：開啟（每日 08:30）",
        )

        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "shared", "/notify off"
            ),
            "已關閉每日推播。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:shared"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:shared"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-other"),
            UserNotifySettings(
                enabled=True,
                daily_time="08:30",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, "shared", "/notify@mybot"
            ),
            "目前每日推播：開啟（每日 21:30）",
        )

        reset_reply = await self.send_command(
            service, line, LINE_CHANNEL, "U-other", "/reset"
        )
        self.assertIn("每日推播：已關閉", reset_reply)
        self.assertEqual(
            self.store.get_notify_setting("line:U-other"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:shared"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, "shared", "/notify@mybot off"
            ),
            "已關閉每日推播。",
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:shared"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:shared"),
            UserNotifySettings(),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])

    async def test_AC_B3_invalid_notify_inputs_preserve_settings_without_searching(
        self,
    ) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            line=line,
            telegram=telegram,
            line_user_ids=("U-a",),
            telegram_chat_ids=("123",),
            clock=self.CLOCK,
        )
        invalid = (
            "/notify 9:00",
            "/notify 24:00",
            "/notify 23:60",
            "/notify 09:00:00",
            "/notify 0900",
            "/notify 09：00",
            "/notify 09:5",
            "/notify -1:00",
            "/notify abc",
            "/notify on",
            "/notify OFF",
            "/notify 09:00 extra",
            "/notify off extra",
        )
        for text in invalid:
            with self.subTest(text=text, state="off"):
                reply = await self.send_command(
                    service, line, LINE_CHANNEL, "U-a", text
                )
                self.assertEqual(reply, NOTIFY_USAGE_MESSAGE)
                self.assertNotIn("已開啟", reply)
                self.assertNotIn("已關閉", reply)
                self.assertEqual(
                    self.store.get_notify_setting("line:U-a"),
                    UserNotifySettings(),
                )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.store.recent_search_count(self.CLOCK, 60), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(line.push_requests, [])

        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify 21:30"
            ),
            "已開啟每日推播：每日 21:30。",
        )
        expected = UserNotifySettings(
            enabled=True,
            daily_time="21:30",
            start_date=date(2026, 12, 14),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"), expected
        )
        for text in invalid:
            with self.subTest(text=text, state="on"):
                reply = await self.send_command(
                    service, line, LINE_CHANNEL, "U-a", text
                )
                self.assertEqual(reply, NOTIFY_USAGE_MESSAGE)
                self.assertNotIn("已開啟", reply)
                self.assertNotIn("已關閉", reply)
                self.assertEqual(
                    self.store.get_notify_setting("line:U-a"), expected
                )

        for text in ("/notify@mybot 24:00", "/notify@mybot OFF"):
            with self.subTest(text=text, channel="telegram"):
                reply = await self.send_command(
                    service, telegram, TELEGRAM_CHANNEL, "123", text
                )
                self.assertEqual(reply, TELEGRAM_NOTIFY_USAGE_MESSAGE)
                self.assertEqual(
                    self.store.get_notify_setting("telegram:123"),
                    UserNotifySettings(),
                )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.store.recent_search_count(self.CLOCK, 60), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])

    async def test_AC_B3_notify_has_no_pending_and_slash_cancels_pending(
        self,
    ) -> None:
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=self.CLOCK,
        )

        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/destination"
        )
        self.assertIn("line:U-a", service._pending_line_settings)
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify"
            ),
            "目前每日推播：關閉",
        )
        self.assertNotIn("line:U-a", service._pending_line_settings)
        before = len(line.reply_requests)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", "KIX")
        )
        self.assertEqual(len(line.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"), UserNotifySettings()
        )
        # /notify status itself does not enter a pending input mode.
        before = len(line.reply_requests)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", "09:00")
        )
        self.assertEqual(len(line.reply_requests), before)
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"), UserNotifySettings()
        )

        await self.send_command(service, line, LINE_CHANNEL, "U-a", "/dates")
        self.assertIn("line:U-a", service._pending_line_settings)
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
            ),
            "已開啟每日推播：每日 09:00。",
        )
        self.assertNotIn("line:U-a", service._pending_line_settings)
        before = len(line.reply_requests)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", "2027-02-08")
        )
        self.assertEqual(len(line.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )

        await self.send_command(
            service, telegram, TELEGRAM_CHANNEL, "123", "/destination"
        )
        self.assertIn("telegram:123", service._pending_telegram_settings)
        self.assertEqual(
            await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, "123", "/notify@mybot"
            ),
            "目前每日推播：關閉",
        )
        self.assertNotIn(
            "telegram:123", service._pending_telegram_settings
        )
        before = len(telegram.reply_requests)
        await service.handle_inbound(
            make_inbound_event(TELEGRAM_CHANNEL, "123", "KIX")
        )
        self.assertEqual(len(telegram.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )

        await self.send_command(
            service, telegram, TELEGRAM_CHANNEL, "123", "/airlines add"
        )
        self.assertIn("telegram:123", service._pending_telegram_settings)
        self.assertEqual(
            await self.send_command(
                service,
                telegram,
                TELEGRAM_CHANNEL,
                "123",
                "/notify@mybot 21:30",
            ),
            "已開啟每日推播：每日 21:30。",
        )
        self.assertNotIn(
            "telegram:123", service._pending_telegram_settings
        )
        before = len(telegram.reply_requests)
        await service.handle_inbound(
            make_inbound_event(TELEGRAM_CHANNEL, "123", "CI")
        )
        self.assertEqual(len(telegram.reply_requests), before)
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 0)
        self.assertEqual(self.search_event_count(), 0)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])

    async def test_AC_B6_reset_clears_search_and_notify_without_affecting_others(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line=line,
            telegram=telegram,
            line_user_ids=(),
            telegram_chat_ids=(),
            clock=clock[0],
        )
        service._clock = lambda: clock[0]
        for client, channel, user, text in (
            (line, LINE_CHANNEL, "U-a", "/notify 09:00"),
            (line, LINE_CHANNEL, "U-b", "/notify 09:00"),
            (telegram, TELEGRAM_CHANNEL, "123", "/notify@mybot 09:00"),
        ):
            await self.send_command(service, client, channel, user, text)
        saved = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 15),
            airlines=("BR", "CI"),
        )
        for key in ("line:U-a", "line:U-b", "telegram:123"):
            self.store.save_user_search_settings(key, saved, clock[0])
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify"
        )
        self.assertEqual(provider.calls, 0)

        reset_reply = await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/reset"
        )
        self.assertIn("FUK", reset_reply)
        self.assertIn("2026-12-15", reset_reply)
        self.assertIn("2026-12-22", reset_reply)
        self.assertIn("每日推播：已關閉", reset_reply)
        self.assertNotIn("每日推播：開啟", reset_reply)
        self.assertNotIn("天", reset_reply)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b"), saved
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-b"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("telegram:123"), saved
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify"
            ),
            "目前每日推播：關閉",
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(self.search_event_count(), 0)

        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-b"]
        )
        self.assertEqual(
            [recipient for recipient, _ in telegram.push_requests], ["123"]
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state(
                "telegram:123", date(2026, 12, 14)
            ),
            "notified",
        )
        self.assertIn(
            "TPE ⇄ KIX", message_text_content(line.push_requests[0][1][0])
        )


class NotifyScheduleTests(ServiceTestsBase):
    def _setup_service(
        self,
        clock: list[datetime],
        provider,
        *,
        line_user_ids: tuple[str, ...] = (),
        telegram_chat_ids: tuple[str, ...] = (),
        **settings_overrides,
    ):
        line = FakeLineClient()
        telegram = FakeTelegramClient()
        service, provider, line = self.make_service(
            provider,
            line=line,
            telegram=telegram,
            line_user_ids=line_user_ids,
            telegram_chat_ids=telegram_chat_ids,
            clock=clock[0],
            **settings_overrides,
        )
        service._clock = lambda: clock[0]
        return service, provider, line, telegram

    async def test_AC_B4_per_user_times_channels_and_daily_results(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line, telegram = self._setup_service(
            clock, provider
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-b", "/notify 21:30"
        )
        await self.send_command(
            service,
            telegram,
            TELEGRAM_CHANNEL,
            "123",
            "/notify@bot 09:00",
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-c", "hello")
        )
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR", "CI"),
            ),
            clock[0],
        )
        self.store.save_user_search_settings(
            "telegram:123",
            UserSearchSettings(
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("JL",),
            ),
            clock[0],
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify"
            ),
            "目前每日推播：開啟（每日 09:00）",
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-b", "/notify"
            ),
            "目前每日推播：開啟（每日 21:30）",
        )
        self.assertEqual(
            await self.send_command(
                service, telegram, TELEGRAM_CHANNEL, "123", "/notify@bot"
            ),
            "目前每日推播：開啟（每日 09:00）",
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-c", "/notify"
            ),
            "目前每日推播：關閉",
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(self.search_event_count(), 0)

        clock[0] = datetime(2026, 12, 14, 8, 59, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(telegram.push_requests, [])

        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 2)
        self.assertEqual(
            [
                (
                    plan.destination,
                    plan.date_start,
                    plan.date_end,
                    plan.airlines,
                )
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
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(
            [recipient for recipient, _ in telegram.push_requests], ["123"]
        )
        line_content = message_text_content(line.push_requests[0][1][0])
        self.assertIn("TPE ⇄ KIX", line_content)
        self.assertIn("回程 2027-02-15", line_content)
        telegram_payload = message_payloads(telegram.push_requests[0][1])[0]
        self.assertIn("TPE ⇄ FUK", str(telegram_payload["text"]))
        self.assertIn("回程 2027-02-13", str(telegram_payload["text"]))
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state(
                "telegram:123", date(2026, 12, 14)
            ),
            "notified",
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-b", date(2026, 12, 14))
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-c", date(2026, 12, 14))
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 2)
        self.assertEqual(self.search_event_count(), 2)
        self.assertEqual(
            self.store.recent_search_count(clock[0], 60), 2
        )

        clock[0] = datetime(2026, 12, 14, 9, 1, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        clock[0] = datetime(2026, 12, 14, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(len(telegram.push_requests), 1)

        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 4)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-a"],
        )
        self.assertEqual(
            [recipient for recipient, _ in telegram.push_requests],
            ["123", "123"],
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state(
                "telegram:123", date(2026, 12, 15)
            ),
            "notified",
        )

        clock[0] = datetime(2026, 12, 15, 21, 30, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 5)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-a", "U-b"],
        )
        self.assertNotIn(
            "U-c", [recipient for recipient, _ in line.push_requests]
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", date(2026, 12, 15)),
            "notified",
        )
        b_content = message_text_content(line.push_requests[-1][1][0])
        self.assertIn("TPE ⇄ FUK", b_content)
        self.assertIn("回程 2026-12-23", b_content)
        self.assertEqual(self.store.search_count(date(2026, 12, 15)), 3)
        # The sliding-window claim pruned the earlier same-day events.
        self.assertEqual(self.store.recent_search_count(clock[0], 60), 1)
        self.assertEqual(self.search_event_count(), 1)

    async def test_AC_B5_set_before_due_pushes_same_day_and_cross_day(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 59, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
            ),
            "已開啟每日推播：每日 09:00。",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B5_set_at_due_time_starts_next_day(self) -> None:
        clock = [datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 15),
            ),
        )
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        clock[0] = datetime(2026, 12, 14, 9, 1, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        clock[0] = datetime(2026, 12, 15, 8, 59, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B5_set_after_due_time_starts_next_day(self) -> None:
        clock = [datetime(2026, 12, 14, 9, 5, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 15),
            ),
        )
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        clock[0] = datetime(2026, 12, 14, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)

    async def test_AC_B5_later_time_change_before_first_due_pushes_same_day(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 9, 5, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").start_date,
            date(2026, 12, 15),
        )
        clock[0] = datetime(2026, 12, 14, 9, 10, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 10:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="10:00",
                start_date=date(2026, 12, 14),
            ),
        )
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        clock[0] = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        clock[0] = datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)

    async def test_AC_B5_service_down_at_due_time_no_catch_up(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        # Service was not running at 09:00 and starts checking at 09:05.
        clock[0] = datetime(2026, 12, 14, 9, 5, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        clock[0] = datetime(2026, 12, 14, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B5_restart_after_due_time_no_catch_up(self) -> None:
        path = self.root / "missed_restart.sqlite3"
        settings = make_settings(self.root)
        clock = [datetime(2026, 12, 14, 8, 50, tzinfo=TAIPEI)]
        provider = dynamic_offer_provider()

        store1 = NotificationStore(path)
        line1 = FakeLineClient()
        try:
            service1 = TravelBotService(
                settings,
                provider,
                line_router(line1),
                store1,
                clock=lambda: clock[0],
            )
            await self.send_command(
                service1, line1, LINE_CHANNEL, "U-a", "/notify 09:00"
            )
        finally:
            store1.close()

        store2 = NotificationStore(path)
        line2 = FakeLineClient()
        try:
            service2 = TravelBotService(
                settings,
                provider,
                line_router(line2),
                store2,
                clock=lambda: clock[0],
            )
            clock[0] = datetime(2026, 12, 14, 9, 5, tzinfo=TAIPEI)
            result = await service2.run_daily_search(clock[0])
            self.assertEqual(result.status, "no_due_users")
            self.assertEqual(provider.calls, 0)
            self.assertEqual(line2.push_requests, [])
            self.assertIsNone(
                store2.get_daily_push_state("line:U-a", date(2026, 12, 14))
            )
        finally:
            store2.close()

        store3 = NotificationStore(path)
        line3 = FakeLineClient()
        try:
            service3 = TravelBotService(
                settings,
                provider,
                line_router(line3),
                store3,
                clock=lambda: clock[0],
            )
            clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
            result = await service3.run_daily_search(clock[0])
            self.assertEqual(result.status, "notified")
            self.assertEqual(len(line3.push_requests), 1)
            self.assertEqual(
                store3.get_daily_push_state("line:U-a", date(2026, 12, 15)),
                "notified",
            )
        finally:
            store3.close()

    async def test_AC_B5_change_time_after_missed_due_pushes_same_day(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        # 09:00 passed without a run; changing to 10:00 still allows today.
        clock[0] = datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 10:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="10:00",
                start_date=date(2026, 12, 14),
            ),
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        clock[0] = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )

    async def test_AC_B5_already_pushed_change_time_and_off_no_repeat(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        clock[0] = datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 10:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a").daily_time, "10:00"
        )
        clock[0] = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        clock[0] = datetime(2026, 12, 14, 10, 5, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify off"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"), UserNotifySettings()
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        clock[0] = datetime(2026, 12, 15, 10, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15))
        )
        clock[0] = datetime(2026, 12, 15, 10, 5, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 11:00"
        )
        clock[0] = datetime(2026, 12, 15, 11, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B5_off_before_due_does_not_push(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 8, 30, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify off"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )

    async def test_AC_B7_notify_and_daily_state_persist_across_restart_and_days(
        self,
    ) -> None:
        path = self.root / "notify_persist.sqlite3"
        settings = make_settings(self.root)
        clock = [datetime(2026, 12, 14, 8, 50, tzinfo=TAIPEI)]
        provider = dynamic_offer_provider()

        store1 = NotificationStore(path)
        line1 = FakeLineClient()
        try:
            service1 = TravelBotService(
                settings,
                provider,
                line_router(line1),
                store1,
                clock=lambda: clock[0],
            )
            self.assertEqual(
                await self.send_command(
                    service1, line1, LINE_CHANNEL, "U-a", "/notify 09:00"
                ),
                "已開啟每日推播：每日 09:00。",
            )
            self.assertEqual(
                store1.get_notify_setting("line:U-a"),
                UserNotifySettings(
                    enabled=True,
                    daily_time="09:00",
                    start_date=date(2026, 12, 14),
                ),
            )
        finally:
            store1.close()

        store2 = NotificationStore(path)
        line2 = FakeLineClient()
        try:
            service2 = TravelBotService(
                settings,
                provider,
                line_router(line2),
                store2,
                clock=lambda: clock[0],
            )
            self.assertEqual(
                store2.get_notify_setting("line:U-a"),
                UserNotifySettings(
                    enabled=True,
                    daily_time="09:00",
                    start_date=date(2026, 12, 14),
                ),
            )
            clock[0] = datetime(2026, 12, 14, 8, 55, tzinfo=TAIPEI)
            result = await service2.run_daily_search(clock[0])
            self.assertEqual(result.status, "no_due_users")
            clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
            result = await service2.run_daily_search(clock[0])
            self.assertEqual(result.status, "notified")
            self.assertEqual(len(line2.push_requests), 1)
            self.assertEqual(
                store2.get_daily_push_state("line:U-a", date(2026, 12, 14)),
                "notified",
            )
        finally:
            store2.close()

        store3 = NotificationStore(path)
        line3 = FakeLineClient()
        try:
            service3 = TravelBotService(
                settings,
                provider,
                line_router(line3),
                store3,
                clock=lambda: clock[0],
            )
            self.assertEqual(
                store3.get_notify_setting("line:U-a"),
                UserNotifySettings(
                    enabled=True,
                    daily_time="09:00",
                    start_date=date(2026, 12, 14),
                ),
            )
            self.assertEqual(
                store3.get_daily_push_state("line:U-a", date(2026, 12, 14)),
                "notified",
            )
            clock[0] = datetime(2026, 12, 14, 9, 5, tzinfo=TAIPEI)
            result = await service3.run_daily_search(clock[0])
            self.assertEqual(result.status, "no_due_users")
            result = await service3.run_daily_search(
                datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
            )
            self.assertEqual(result.status, "no_due_users")
            self.assertEqual(line3.push_requests, [])
            self.assertEqual(provider.calls, 1)
        finally:
            store3.close()

        store4 = NotificationStore(path)
        line4 = FakeLineClient()
        try:
            service4 = TravelBotService(
                settings,
                provider,
                line_router(line4),
                store4,
                clock=lambda: clock[0],
            )
            self.assertEqual(
                store4.get_notify_setting("line:U-a"),
                UserNotifySettings(
                    enabled=True,
                    daily_time="09:00",
                    start_date=date(2026, 12, 14),
                ),
            )
            self.assertEqual(
                store4.get_daily_push_state("line:U-a", date(2026, 12, 14)),
                "notified",
            )
            clock[0] = datetime(2026, 12, 15, 8, 50, tzinfo=TAIPEI)
            result = await service4.run_daily_search(clock[0])
            self.assertEqual(result.status, "no_due_users")
            clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
            result = await service4.run_daily_search(clock[0])
            self.assertEqual(result.status, "notified")
            self.assertEqual(len(line4.push_requests), 1)
            self.assertEqual(
                store4.get_daily_push_state("line:U-a", date(2026, 12, 15)),
                "notified",
            )
            self.assertEqual(
                store4.get_daily_push_state("line:U-a", date(2026, 12, 14)),
                "notified",
            )
            self.assertEqual(provider.calls, 2)
        finally:
            store4.close()

    async def test_AC_B7_v3_database_upgrade_keeps_data_and_defaults_notify_off(
        self,
    ) -> None:
        path = self.root / "legacy_v3_notify.sqlite3"
        connection = sqlite3.connect(path)
        with connection:
            connection.executescript(
                """
                CREATE TABLE schedule_runs (
                    local_date TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE user_search_settings (
                    user_id TEXT PRIMARY KEY,
                    destination TEXT,
                    trip_days INTEGER,
                    date_start TEXT,
                    date_end TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE user_airline_settings (
                    user_id TEXT PRIMARY KEY,
                    airlines TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE registered_recipients (
                    id INTEGER PRIMARY KEY,
                    channel TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    registered_at TEXT NOT NULL,
                    UNIQUE(channel, user_id)
                );
                CREATE TABLE source_budget_daily (
                    local_date TEXT PRIMARY KEY,
                    manual_queries INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE search_events (
                    id INTEGER PRIMARY KEY,
                    occurred_at_us INTEGER NOT NULL
                );
                PRAGMA user_version = 3;
                """
            )
            connection.execute(
                "INSERT INTO schedule_runs(local_date, status, updated_at) "
                "VALUES (?, ?, ?)",
                ("2026-12-13", "notified", "2026-12-13T09:00:00+08:00"),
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
                    "2026-12-14T08:00:00+08:00",
                ),
            )
            connection.execute(
                "INSERT INTO user_airline_settings(user_id, airlines, updated_at) "
                "VALUES (?, ?, ?)",
                ("line:U-legacy", '["BR", "CI"]', "2026-12-14T08:00:00+08:00"),
            )
            connection.execute(
                "INSERT INTO registered_recipients(channel, user_id, registered_at) "
                "VALUES (?, ?, ?)",
                ("line", "U-legacy", "2026-12-14T08:00:00+08:00"),
            )
            connection.execute(
                "INSERT INTO registered_recipients(channel, user_id, registered_at) "
                "VALUES (?, ?, ?)",
                ("telegram", "999", "2026-12-14T08:00:00+08:00"),
            )
            connection.execute(
                "INSERT INTO source_budget_daily(local_date, manual_queries, updated_at) "
                "VALUES (?, ?, ?)",
                ("2026-12-14", 2, "2026-12-14T08:30:00+08:00"),
            )
            connection.execute(
                "INSERT INTO search_events(occurred_at_us) VALUES (?)",
                (123456,),
            )
        connection.close()

        settings = make_settings(self.root, airlines=("BR", "CI", "JL"))
        clock = [datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)]
        provider = FakeFlightProvider()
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
                    airlines=("BR", "CI"),
                ),
            )
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-legacy"), ("telegram", "999")),
            )
            self.assertEqual(store.search_count(date(2026, 12, 14)), 2)
            self.assertEqual(
                int(
                    store._connection.execute(
                        "SELECT COUNT(*) FROM search_events"
                    ).fetchone()[0]
                ),
                1,
            )
            self.assertEqual(
                store.schedule_status(date(2026, 12, 13)), "notified"
            )
            for key in ("line:U-legacy", "telegram:999"):
                self.assertEqual(
                    store.get_notify_setting(key), UserNotifySettings()
                )
                self.assertIsNone(
                    store.get_daily_push_state(key, date(2026, 12, 14))
                )
            service = TravelBotService(
                settings,
                provider,
                line_router(line),
                store,
                clock=lambda: clock[0],
            )
            result = await service.run_daily_search(clock[0])
            self.assertEqual(result.status, "no_due_users")
            self.assertEqual(provider.plans, [])
            self.assertEqual(line.push_requests, [])
            self.assertEqual(store.search_count(date(2026, 12, 14)), 2)
            self.assertEqual(
                int(
                    store._connection.execute(
                        "SELECT COUNT(*) FROM search_events"
                    ).fetchone()[0]
                ),
                1,
            )
            self.assertEqual(
                await self.send_command(
                    service, line, LINE_CHANNEL, "U-legacy", "/notify"
                ),
                "目前每日推播：關閉",
            )
            clock[0] = datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)
            self.assertEqual(
                await self.send_command(
                    service, line, LINE_CHANNEL, "U-legacy", "/notify 08:30"
                ),
                "已開啟每日推播：每日 08:30。",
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
                reopened.get_notify_setting("line:U-legacy"),
                UserNotifySettings(
                    enabled=True,
                    daily_time="08:30",
                    start_date=date(2026, 12, 14),
                ),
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
            self.assertEqual(reopened.search_count(date(2026, 12, 14)), 2)
            self.assertEqual(
                reopened.schedule_status(date(2026, 12, 13)), "notified"
            )
        finally:
            reopened.close()

    async def test_AC_B7_reset_clears_today_state_for_all_statuses_only(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)]
        service, _, line, _ = self._setup_service(
            clock,
            FakeFlightProvider(),
            line_user_ids=("U-a", "U-b"),
        )
        today = date(2026, 12, 14)
        yesterday = date(2026, 12, 13)
        self.seed_notify(
            "line:U-b", now=clock[0], start_date=today
        )
        self.assertEqual(
            self.store.claim_due_notify_users(today, "09:00", clock[0]),
            ("line:U-b",),
        )
        self.store.update_daily_push_state(
            "line:U-b", today, "notified", clock[0]
        )
        self.store.save_notify_setting(
            "line:U-a", "09:00", yesterday, clock[0]
        )
        self.assertEqual(
            self.store.claim_due_notify_users(yesterday, "09:00", clock[0]),
            ("line:U-a",),
        )
        self.store.update_daily_push_state(
            "line:U-a", yesterday, "notified", clock[0]
        )
        statuses = (
            "notified",
            "no_matches",
            "quota_exhausted",
            "provider_error",
            "delivery_error",
            "source_unconfigured",
            "message_too_long",
            "failed",
            "claimed",
        )
        for status in statuses:
            with self.subTest(status=status):
                self.store.save_notify_setting(
                    "line:U-a", "09:00", yesterday, clock[0]
                )
                self.assertEqual(
                    self.store.claim_due_notify_users(
                        today, "09:00", clock[0]
                    ),
                    ("line:U-a",),
                )
                if status != "claimed":
                    self.store.update_daily_push_state(
                        "line:U-a", today, status, clock[0]
                    )
                reply = await self.send_command(
                    service, line, LINE_CHANNEL, "U-a", "/reset"
                )
                self.assertIn("每日推播：已關閉", reply)
                self.assertEqual(
                    self.store.get_notify_setting("line:U-a"),
                    UserNotifySettings(),
                )
                self.assertIsNone(
                    self.store.get_daily_push_state("line:U-a", today)
                )
                self.assertEqual(
                    self.store.get_daily_push_state("line:U-a", yesterday),
                    "notified",
                )
                self.assertEqual(
                    self.store.get_daily_push_state("line:U-b", today),
                    "notified",
                )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify"
            ),
            "目前每日推播：關閉",
        )

    async def test_ADD_B2_AC_B13_reset_allows_same_day_repush_and_next_day(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        provider = dynamic_offer_provider()
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(provider.calls, 1)

        clock[0] = datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)
        reset_reply = await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/reset"
        )
        self.assertIn("每日推播：已關閉", reset_reply)
        self.assertNotIn("每日推播：開啟", reset_reply)
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(),
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify"
            ),
            "目前每日推播：關閉",
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 12:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="12:00",
                start_date=date(2026, 12, 14),
            ),
        )
        clock[0] = datetime(2026, 12, 14, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        clock[0] = datetime(2026, 12, 15, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 3)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_ADD_B2_AC_B13_reset_then_past_time_first_push_next_day(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        clock[0] = datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/reset"
        )
        self.assertEqual(
            await self.send_command(
                service, line, LINE_CHANNEL, "U-a", "/notify"
            ),
            "目前每日推播：關閉",
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 08:00"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="08:00",
                start_date=date(2026, 12, 15),
            ),
        )
        clock[0] = datetime(2026, 12, 14, 23, 59, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)
        clock[0] = datetime(2026, 12, 15, 7, 59, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)
        clock[0] = datetime(2026, 12, 15, 8, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            None,
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_ADD_B2_AC_B13_without_reset_no_same_day_repeat(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 1)
        clock[0] = datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 12:00"
        )
        clock[0] = datetime(2026, 12, 14, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        clock[0] = datetime(2026, 12, 15, 12, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 2)
        clock[0] = datetime(2026, 12, 15, 12, 30, tzinfo=TAIPEI)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify off"
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 14:00"
        )
        clock[0] = datetime(2026, 12, 15, 14, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(len(line.push_requests), 2)
        clock[0] = datetime(2026, 12, 16, 14, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(line.push_requests), 3)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 16)),
            "notified",
        )

    async def test_AC_B12_unfollow_stops_push_keeps_setting_and_refollow_recovers(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        provider = dynamic_offer_provider()
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-b", "/notify 09:00"
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", kind="unfollow")
        )
        self.assertNotIn(
            ("line", "U-a"), self.store.list_recipients()
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        # Status handling keeps the retained value without registering.
        before = len(line.reply_requests)
        await service.handle_search_command(
            ReplyTarget("status"),
            line_recipient("U-a"),
            parse_slash_command("/notify"),
        )
        self.assertEqual(len(line.reply_requests), before + 1)
        self.assertEqual(
            line.reply_requests[-1][1][0].text,
            "目前每日推播：開啟（每日 09:00）",
        )
        self.assertNotIn(
            ("line", "U-a"), self.store.list_recipients()
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-b"]
        )
        self.assertEqual(provider.calls, 1)
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", date(2026, 12, 14)),
            "notified",
        )

        clock[0] = datetime(2026, 12, 14, 9, 5, tzinfo=TAIPEI)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", kind="welcome")
        )
        self.assertEqual(
            self.store.list_recipients(),
            (("line", "U-b"), ("line", "U-a")),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "no_due_users")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-b"]
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )

        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-b", "U-b", "U-a"],
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-b", date(2026, 12, 15)),
            "notified",
        )
        self.assertEqual(provider.calls, 2)

    async def test_AC_B12_refollow_before_due_restores_same_day_push(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        provider = dynamic_offer_provider()
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", kind="unfollow")
        )
        self.assertNotIn(
            ("line", "U-a"), self.store.list_recipients()
        )
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", kind="welcome")
        )
        self.assertIn(("line", "U-a"), self.store.list_recipients())
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )

    async def test_AC_B12_unfollow_during_background_search_no_stale_push(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 59, tzinfo=TAIPEI)]
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.tick_due_notifications(clock[0])
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.matches, 1)
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", kind="unfollow")
        )
        self.assertNotIn(
            ("line", "U-a"), self.store.list_recipients()
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2026, 12, 14),
            ),
        )
        provider.release_first.set()
        await self.drain_background_tasks(service)
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)

        await service.handle_inbound(
            make_inbound_event(LINE_CHANNEL, "U-a", kind="welcome")
        )
        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )

    async def test_AC_B6_reset_during_background_search_no_stale_push(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 59, tzinfo=TAIPEI)]
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line, _ = self._setup_service(clock, provider)
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(destination="KIX"),
            clock[0],
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.tick_due_notifications(clock[0])
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.matches, 1)
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        reset_reply = await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/reset"
        )
        self.assertIn("每日推播：已關閉", reset_reply)
        provider.release_first.set()
        await self.drain_background_tasks(service)
        self.assertEqual(line.push_requests, [])
        self.assertEqual(
            self.store.get_notify_setting("line:U-a"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)

    async def test_tick_due_notifications_claims_and_background_task_notifies(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock, dynamic_offer_provider()
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.tick_due_notifications(clock[0])
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.matches, 1)
        await self.drain_background_tasks(service)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 1)
        again = await service.tick_due_notifications(clock[0])
        self.assertEqual(again.status, "no_due_users")
        await self.drain_background_tasks(service)
        self.assertEqual(len(line.push_requests), 1)

    async def test_tick_slow_provider_does_not_block_next_minute_claim(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-b", "/notify 09:01"
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("JL",),
            ),
            clock[0],
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        first_tick = await service.tick_due_notifications(clock[0])
        self.assertEqual(first_tick.status, "claimed")
        self.assertEqual(first_tick.matches, 1)
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "claimed",
        )
        clock[0] = datetime(2026, 12, 14, 9, 1, tzinfo=TAIPEI)
        second_tick = await service.tick_due_notifications(clock[0])
        self.assertEqual(second_tick.status, "claimed")
        self.assertEqual(second_tick.matches, 1)
        provider.release_first.set()
        await self.drain_background_tasks(service)
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 2)
        self.assertEqual(
            sorted(recipient for recipient, _ in line.push_requests),
            ["U-a", "U-b"],
        )
        for key in ("line:U-a", "line:U-b"):
            self.assertEqual(
                self.store.get_daily_push_state(key, date(2026, 12, 14)),
                "notified",
            )

    async def test_AC_B8_same_minute_shared_different_criteria_separate_and_cache(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line, _ = self._setup_service(clock, provider)
        for user, time_value in (
            ("U-a", "09:00"),
            ("U-b", "09:00"),
            ("U-d", "09:00"),
            ("U-c", "09:30"),
        ):
            await self.send_command(
                service,
                line,
                LINE_CHANNEL,
                user,
                f"/notify {time_value}",
            )
        self.store.save_user_search_settings(
            "line:U-d",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("JL",),
            ),
            clock[0],
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 2)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b", "U-d"],
        )
        by_recipient = {
            recipient: messages[0]
            for recipient, messages in line.push_requests
        }
        self.assertEqual(by_recipient["U-a"], by_recipient["U-b"])
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(by_recipient["U-a"])
        )
        self.assertIn(
            "TPE ⇄ KIX", message_text_content(by_recipient["U-d"])
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-c", date(2026, 12, 14)),
            None,
        )

        clock[0] = datetime(2026, 12, 14, 9, 30, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.store.search_count(date(2026, 12, 14)), 2)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b", "U-d", "U-c"],
        )
        self.assertEqual(
            line.push_requests[-1][1][0], by_recipient["U-a"]
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-c", date(2026, 12, 14)),
            "notified",
        )

    async def test_AC_B9_quota_exhausted_recovers_next_day(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 0, tzinfo=TAIPEI)]
        service, provider, line, _ = self._setup_service(
            clock,
            dynamic_offer_provider(),
            line_user_ids=("U-a",),
            daily_search_limit=1,
        )
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        self.assertEqual(
            self.store.claim_search(
                date(2026, 12, 14),
                clock[0],
                daily_limit=1,
            ),
            "claimed",
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "quota_exhausted")
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "quota_exhausted",
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        clock[0] = datetime(2026, 12, 15, 9, 0, tzinfo=TAIPEI)
        result = await service.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 15)),
            "notified",
        )
        self.assertEqual(self.store.search_count(date(2026, 12, 15)), 1)

    async def test_service_close_cancels_background_task(self) -> None:
        clock = [datetime(2026, 12, 14, 8, 59, tzinfo=TAIPEI)]
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.tick_due_notifications(clock[0])
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.matches, 1)
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        task = next(iter(service._background_tasks))
        await service.close()
        self.assertTrue(task.cancelled())
        self.assertEqual(service._background_tasks, set())
        self.assertEqual(service._active_claims, {})
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        closing = await service.tick_due_notifications(clock[0])
        self.assertEqual(closing.status, "closing")
        self.assertEqual(provider.calls, 1)


    async def test_AC_B5_cancelled_background_task_then_changed_time_same_day_pushes(
        self,
    ) -> None:
        clock = [datetime(2026, 12, 14, 8, 59, tzinfo=TAIPEI)]
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line, _ = self._setup_service(clock, provider)
        await self.send_command(
            service, line, LINE_CHANNEL, "U-a", "/notify 09:00"
        )
        clock[0] = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
        result = await service.tick_due_notifications(clock[0])
        self.assertEqual(result.status, "claimed")
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        await service.close()
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14))
        )
        # Restart-like fresh service on the same DB; user moves to 10:00.
        provider.release_first.set()
        fresh, fresh_provider, fresh_line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=(),
            clock=clock[0],
        )
        fresh._clock = lambda: clock[0]
        await self.send_command(
            fresh, fresh_line, LINE_CHANNEL, "U-a", "/notify 10:00"
        )
        clock[0] = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
        result = await fresh.run_daily_search(clock[0])
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(fresh_line.push_requests), 1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "notified",
        )


    async def test_AC_B5_cancelled_during_push_keeps_pushing_state_and_does_not_retry(
        self,
    ) -> None:
        class BlockingPushLine(FakeLineClient):
            def __init__(self) -> None:
                super().__init__()
                self.push_started = asyncio.Event()
                self.push_release = asyncio.Event()

            async def push(self, user, messages) -> None:
                self.push_started.set()
                await self.push_release.wait()
                await super().push(user, messages)

        clock = [datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)]
        line = BlockingPushLine()
        provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2026, 12, 15),
                    return_date=date(2026, 12, 22),
                    offers=(
                        make_offer(
                            departure_date=date(2026, 12, 15),
                            return_date=date(2026, 12, 22),
                        ),
                    ),
                ),
            )
        )
        service, provider, _ = self.make_service(
            provider,
            line=line,
            line_user_ids=("U-a",),
            clock=clock[0],
        )
        self.seed_notify(
            "line:U-a",
            daily_time="09:00",
            start_date=date(2026, 12, 14),
            now=clock[0],
        )
        task = asyncio.create_task(service.run_daily_search(clock[0]))
        await asyncio.wait_for(line.push_started.wait(), timeout=1)
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "pushing",
        )
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        # Delivery outcome is uncertain after cancellation mid-push: keep the
        # non-retryable state instead of clearing it as an unpushed claim.
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", date(2026, 12, 14)),
            "pushing",
        )
        again = await service.run_daily_search(clock[0])
        self.assertEqual(again.status, "no_due_users")
        self.assertEqual(line.push_requests, [])
        self.assertEqual(len(provider.plans), 1)
        line.push_release.set()


class CompatibilityAndCacheTests(ServiceTestsBase):
    CLOCK = datetime(2026, 12, 21, 9, 0, tzinfo=TAIPEI)

    async def test_AC_A18_different_airlines_no_shared_cache_same_criteria_shared(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
            airlines=("BR", "CI", "JL"),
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

        settings = make_settings(
            self.root, airlines=("BR", "CI", "JL")
        )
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
            self.assertEqual(criteria.airlines, ("BR", "CI", "JL"))

            await service.handle_immediate_query(
                ReplyTarget("q1"), line_recipient("U-legacy")
            )
            self.assertEqual(provider.plans[0].destination, "KIX")
            self.assertEqual(provider.plans[0].date_start, date(2027, 2, 8))
            self.assertEqual(provider.plans[0].date_end, date(2027, 2, 21))
            self.assertEqual(provider.plans[0].airlines, ("BR", "CI", "JL"))
            self.assertIn(
                "回程 2027-02-21",
                message_text_content(line.push_requests[0][1][0]),
            )

            await service.handle_inbound(
                make_inbound_event(
                    LINE_CHANNEL, "U-legacy", "/airlines toggle JL"
                )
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
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
