from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    FakeTelegramClient,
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
from travelbot.bot.commands import CommandError, parse_slash_command
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.models import SearchCriteria, SearchOutcome, UserSearchSettings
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


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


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
        date_start: date | None = None,
        date_end: date | None = None,
        line_user_ids: tuple[str, ...] = ("U-allowed",),
        telegram_chat_ids: tuple[str, ...] = (),
        **settings_overrides,
    ) -> tuple[TravelBotService, FakeFlightProvider, FakeLineClient]:
        settings = make_settings(self.root, **settings_overrides)
        provider = provider or FakeFlightProvider()
        line = line or FakeLineClient()
        for user_id in line_user_ids:
            self.store.register_recipient(LINE_CHANNEL, user_id, NOW)
        for chat_id in telegram_chat_ids:
            self.store.register_recipient(TELEGRAM_CHANNEL, chat_id, NOW)
        service = TravelBotService(
            settings,
            provider,
            line_router(line),
            self.store,
            clock=lambda: NOW,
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
                trip_days=settings.trip_days,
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
        results = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 13),
                offers=(
                    make_offer(total_price_twd=18000),
                    make_offer(total_price_twd=16000),
                ),
            ),
            make_date_result(
                date(2027, 2, 9),
                return_date=date(2027, 2, 14),
                offers=(make_offer(
                    departure_date=date(2027, 2, 9),
                    return_date=date(2027, 2, 14),
                    total_price_twd=17000,
                ),),
            ),
        )
        provider = FakeFlightProvider(results)
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        outcome = await service.search(criteria=self.search_criteria)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(
            [offer.total_price_twd for offer in outcome.offers], [16000, 17000]
        )
        self.assertEqual(len(provider.plans), 1)
        plan = provider.plans[0]
        self.assertEqual(plan.origin, "TPE")
        self.assertEqual(plan.destination, "FUK")
        self.assertEqual(plan.departure_dates, (date(2027, 2, 8), date(2027, 2, 9)))
        self.assertEqual(plan.return_date(date(2027, 2, 8)), date(2027, 2, 13))
        self.assertEqual(plan.trip_days, 6)
        self.assertEqual(plan.airlines, ("CI", "BR", "JL", "CX", "JX", "IT"))

    async def test_omitted_date_becomes_error_but_successes_are_kept(self) -> None:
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
            date_end=date(2027, 2, 14),
        )
        outcome = await service.search(criteria=self.search_criteria)
        self.assertEqual(outcome.status, "results")
        self.assertEqual(len(outcome.offers), 1)
        self.assertEqual(outcome.failed_dates, (date(2027, 2, 9),))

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
        self.assertEqual(first.failed_dates, (date(2027, 2, 9),))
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
        self.assertEqual(
            self.store.claim_search(NOW.date(), NOW, daily_limit=1), "claimed"
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "quota_exhausted")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "quota_exhausted"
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
        first = await service.search(manual=True, criteria=self.search_criteria)
        self.assertEqual(first.status, "results")
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(self.store.schedule_status(NOW.date()), "notified")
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

    async def test_all_past_dates_is_no_results_without_calling_provider(self) -> None:
        provider = FakeFlightProvider()
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        service._clock = lambda: datetime(
            2027, 3, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        outcome = await service.search(criteria=self.search_criteria)
        self.assertEqual(outcome.status, "no_results")
        self.assertEqual(provider.plans, [])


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
            line_user_ids=("U-a",),
            daily_search_limit=10,
            rate_limit_max_queries=1,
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
        self.assertEqual(first.status, "results")
        self.assertEqual(self.store.recent_search_count(NOW, 60), 1)

        scheduled = await service.run_daily_search(NOW)
        self.assertEqual(scheduled.status, "notified")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 2)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a"]
        )

        # Manual pushes (scheduled=False) are also counted but not blocked.
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="NRT",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
            NOW,
        )
        manual_push = await service.run_daily_search(NOW, scheduled=False)
        self.assertEqual(manual_push.status, "notified")
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(self.store.search_count(NOW.date()), 3)
        self.assertEqual(self.store.recent_search_count(NOW, 60), 3)
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-a"],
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

    async def test_partial_failure_adds_status_bubble(self) -> None:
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
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        outcome = await service.search(criteria=self.search_criteria)
        messages = service.format_push_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(messages), 1)
        content = message_text_content(messages[0])
        self.assertIn("部分日期查價失敗（1 天）", content)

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

    async def test_oversized_url_is_skipped_and_next_date_fills_carousel(self) -> None:
        results = tuple(
            make_date_result(
                date(2027, 2, 8 + offset),
                return_date=date(2027, 2, 13 + offset),
                offers=(
                    make_offer(
                        departure_date=date(2027, 2, 8 + offset),
                        return_date=date(2027, 2, 13 + offset),
                        total_price_twd=10000 + offset,
                        booking_url=(
                            "https://example.com/" + "x" * 10001
                            if offset == 0
                            else "https://www.google.com/travel/flights/search?tfs=ok"
                        ),
                    ),
                ),
            )
            for offset in range(9)
        )
        provider = FakeFlightProvider(results)
        service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
        )
        outcome = await service.search(criteria=self.search_criteria)
        messages = service.format_push_messages(LINE_CHANNEL, outcome)
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(messages[0].offers), 8)
        self.assertEqual(
            [offer.departure_date for offer in messages[0].offers],
            [date(2027, 2, 9 + offset) for offset in range(8)],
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
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 1)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(self.store.schedule_status(NOW.date()), "notified")
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "already_run")
        self.assertEqual(len(line.push_requests), 1)

    async def test_provider_error_is_recorded_and_not_retried_same_day(self) -> None:
        provider = FakeFlightProvider(error=RuntimeError("blocked"))
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "provider_error")
        self.assertEqual(line.push_requests, [])
        self.assertEqual(self.store.schedule_status(NOW.date()), "provider_error")
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "already_run")

    async def test_no_recipients_skips_before_search_and_schedule_claim(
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
        self.assertEqual(result.status, "no_recipients")
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(self.store.schedule_status(NOW.date()))

    async def test_line_client_unconfigured_skips_before_search(self) -> None:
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
            line=FakeLineClient(configured=False),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "line_unconfigured")
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(self.store.schedule_status(NOW.date()))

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
            line_user_ids=("U-a", "U-b"),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a", "U-b"]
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
        line.fail_push_request_at = 1
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "notified_partial"
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a", "U-b"]
        )
        self.assertEqual(
            [recipient for recipient, _ in line.pushes], ["U-b"]
        )
        again = await service.run_daily_search(NOW)
        self.assertEqual(again.status, "already_run")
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
        line.fail_push_request_at = 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "delivery_error")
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

    async def test_scheduled_partial_date_failure_marks_notified_partial(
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
        service, _, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 14),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "notified_partial"
        )
        self.assertEqual(len(line.push_requests), 1)
        self.assertIn(
            "部分日期查價失敗",
            message_text_content(line.push_requests[0][1][0]),
        )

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
        line.fail_all_push_requests = True
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "delivery_error")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "delivery_error"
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

    async def test_interrupted_schedule_can_be_reclaimed(self) -> None:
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
        task = asyncio.create_task(service.run_daily_search(NOW))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.store.schedule_status(NOW.date()), "interrupted")
        provider.release.set()
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(self.store.schedule_status(NOW.date()), "notified")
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

        await self.send_slash(service, "r3", "U-a", "/days 8")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").trip_days, 8
        )
        self.assertEqual(service.effective_criteria(line_recipient("U-a")).trip_days, 8)
        self.assertIn("8 天", line.reply_requests[2][1][0].text)

        await self.send_slash(service, "r4", "U-a", "/days")
        self.assertIn("8 天", line.reply_requests[3][1][0].text)

        await self.send_slash(
            service, "r5", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        settings = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 21)),
        )
        self.assertIn("14 天", line.reply_requests[4][1][0].text)

        await self.send_slash(service, "r6", "U-a", "/dates")
        self.assertIn("2027-02-08", line.reply_requests[5][1][0].text)
        self.assertIn("2027-02-21", line.reply_requests[5][1][0].text)

        await self.send_slash(service, "r7", "U-a", "/reset")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertEqual(service.effective_criteria(line_recipient("U-a")).trip_days, 6)
        reset_text = line.reply_requests[6][1][0].text
        self.assertIn("FUK", reset_text)
        self.assertIn("6 天", reset_text)
        self.assertIn("2026-12-15", reset_text)
        self.assertIn("2026-12-28", reset_text)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_AC2b_boundaries_and_persistence_across_restart(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        settings = make_settings(self.root)
        line = FakeLineClient()
        first_store = NotificationStore(settings.state_path)
        first_service = TravelBotService(
            settings, provider, line_router(line), first_store, clock=lambda: NOW
        )
        try:
            for text in ("/days 2", "/days 14"):
                await self.send_slash(
                    first_service, "r", "U-a", text
                )
                command = parse_slash_command(text)
                assert command is not None and command.trip_days is not None
                self.assertEqual(
                    first_store.get_user_search_settings("line:U-a").trip_days,
                    command.trip_days,
                )
            with self.assertRaises(CommandError) as raised:
                parse_slash_command("/days 15")
            self.assertIn("2～14", str(raised.exception))
            await self.send_slash(first_service, "r", "U-a", "/days 8")
        finally:
            first_store.close()

        second_store = NotificationStore(settings.state_path)
        second_service = TravelBotService(
            settings, provider, line_router(line), second_store, clock=lambda: NOW
        )
        try:
            self.assertEqual(second_service.effective_criteria(line_recipient("U-a")).trip_days, 8)
            criteria = second_service.effective_criteria(line_recipient("U-a"))
            self.assertEqual(criteria.date_start, date(2026, 12, 15))
            self.assertEqual(criteria.date_end, date(2026, 12, 28))
            outcome = await second_service.search(manual=True, criteria=criteria)
            self.assertEqual(outcome.status, "results")
            self.assertEqual(provider.plans[-1].trip_days, 8)
            self.assertEqual(
                provider.plans[-1].return_date(date(2026, 12, 15)),
                date(2026, 12, 22),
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
            service, "r0", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        await self.send_slash(service, "r1", "U-a", "/destination kix")
        await self.send_slash(service, "r2", "U-a", "/days 8")
        await self.send_slash(
            service, "r3", "U-b", "/dates 2027-02-08 2027-02-21"
        )
        await service.handle_immediate_query(ReplyTarget("q1"), line_recipient("U-a"))
        await service.handle_immediate_query(ReplyTarget("q2"), line_recipient("U-b"))
        self.assertEqual(
            [(plan.destination, plan.trip_days) for plan in provider.plans],
            [("KIX", 8), ("FUK", 6)],
        )
        self.assertEqual(
            provider.plans[0].return_date(date(2027, 2, 8)),
            date(2027, 2, 15),
        )
        self.assertEqual(
            provider.plans[1].return_date(date(2027, 2, 8)),
            date(2027, 2, 13),
        )
        a_result = line.push_requests[0][1][0]
        b_result = line.push_requests[1][1][0]
        self.assertIn("TPE ⇄ KIX", message_text_content(a_result))
        self.assertIn("回程 2027-02-15", message_text_content(a_result))
        self.assertIn("回程 2027-02-13", message_text_content(b_result))
        self.assertEqual(self.store.search_count(NOW.date()), 2)

        pushes_before = len(line.push_requests)
        replies_before = len(line.reply_requests)
        await service.handle_immediate_query(ReplyTarget("q3"), line_recipient("U-a"))
        cached = line.reply_requests[replies_before][1][0]
        self.assertEqual(cached, a_result)
        self.assertEqual(len(line.push_requests), pushes_before)
        self.assertEqual(len(provider.plans), 2)

    async def test_AC4_cache_key_includes_destination_and_dates(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
        )
        await service.handle_immediate_query(ReplyTarget("q1"), line_recipient("U-a"))
        await self.send_slash(service, "r1", "U-a", "/destination KIX")
        await service.handle_immediate_query(ReplyTarget("q2"), line_recipient("U-a"))
        await self.send_slash(
            service, "r2", "U-a", "/dates 2027-02-08 2027-02-21"
        )
        await service.handle_immediate_query(ReplyTarget("q3"), line_recipient("U-a"))
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(
            [(plan.destination, plan.departure_dates[0]) for plan in provider.plans],
            [
                ("FUK", date(2026, 12, 15)),
                ("KIX", date(2026, 12, 15)),
                ("KIX", date(2027, 2, 8)),
            ],
        )
        self.assertEqual(self.store.search_count(NOW.date()), 3)

    async def test_AC5_setting_validation_uses_candidate_effective_combination(
        self,
    ) -> None:
        service, provider, line = self.make_service()
        await self.send_slash(service, "r1", "U-a", "/days 10")
        self.assertIn("10 天", line.reply_requests[-1][1][0].text)

        await self.send_slash(
            service, "r2", "U-a", "/dates 2027-02-08 2027-02-14"
        )
        self.assertIn("不得大於搜索天數", line.reply_requests[-1][1][0].text)
        settings = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(settings.trip_days, 10)
        self.assertIsNone(settings.date_start)
        self.assertIsNone(settings.date_end)

        await self.send_slash(
            service, "r3", "U-a", "/dates 2027-02-08 2027-02-08"
        )
        self.assertIn("不得大於搜索天數", line.reply_requests[-1][1][0].text)

        await self.send_slash(
            service, "r4", "U-a", "/dates 2027-02-08 2027-02-17"
        )
        settings = self.store.get_user_search_settings("line:U-a")
        self.assertEqual(
            (settings.date_start, settings.date_end),
            (date(2027, 2, 8), date(2027, 2, 17)),
        )

        await self.send_slash(service, "r5", "U-a", "/days 11")
        self.assertIn("不得大於搜索天數", line.reply_requests[-1][1][0].text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").trip_days, 10
        )

        await self.send_slash(service, "r6", "U-a", "/destination TPE")
        self.assertIn("不得與出發地相同", line.reply_requests[-1][1][0].text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, None
        )

        await self.send_slash(service, "r7", "U-a", "/destination fuk")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a").destination, "FUK"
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
            trip_days=6,
        )
        self.store.save_user_search_settings("line:U-a", UserSearchSettings(destination="KIX"), NOW
        )
        await self.send_slash(service, "r1", "U-a", "/destination")
        self.assertIn("FUK", line.reply_requests[-1][1][0].text)
        await self.send_slash(service, "r2", "U-a", "/days 8")
        self.assertIn("8 天", line.reply_requests[-1][1][0].text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(trip_days=8),
        )
        await self.send_slash(service, "r3", "U-a", "/query")
        self.assertEqual(provider.plans[-1].destination, "FUK")
        self.assertEqual(provider.plans[-1].trip_days, 8)
        await self.send_slash(service, "r4", "U-a", "/reset")
        self.assertEqual(
            self.store.get_user_search_settings("line:U-a"),
            UserSearchSettings(),
        )
        self.assertIn("FUK", line.reply_requests[-1][1][0].text)

        provider2 = PlanAwareProvider(results_for_plan)
        service2, provider2, line2 = self.make_service(
            provider2,  # type: ignore[arg-type]
            trip_days=10,
        )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
            NOW,
        )
        await self.send_slash(service2, "r5", "U-b", "/days")
        self.assertIn("7 天", line2.reply_requests[-1][1][0].text)
        await self.send_slash(service2, "r6", "U-b", "/dates")
        date_text = line2.reply_requests[-1][1][0].text
        self.assertIn("2027-02-08", date_text)
        self.assertIn("2027-02-14", date_text)
        await self.send_slash(service2, "r7", "U-b", "/destination kix")
        self.assertIn("KIX", line2.reply_requests[-1][1][0].text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-b"),
            UserSearchSettings(
                destination="KIX",
                trip_days=7,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
        )
        await service2.handle_immediate_query(ReplyTarget("r8"), line_recipient("U-b"))
        plan = provider2.plans[-1]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.trip_days, 7)
        self.assertEqual(plan.departure_dates, (date(2027, 2, 8),))
        self.assertEqual(plan.return_date(date(2027, 2, 8)), date(2027, 2, 14))

    async def test_AC6_default_dates_are_dynamic_and_reset_restores_them(
        self,
    ) -> None:
        service, _, line = self.make_service()
        service._clock = lambda: datetime(
            2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 30))
        await self.send_slash(service, "r1", "U-a", "/dates 2027-02-08 2027-02-21")
        await self.send_slash(service, "r2", "U-a", "/reset")
        self.assertIn("2026-12-17", line.reply_requests[-1][1][0].text)
        self.assertIn("2026-12-30", line.reply_requests[-1][1][0].text)

    async def test_AC3_daily_push_uses_tomorrow_window_without_personal_dates(
        self,
    ) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
        )
        self.store.register_recipient(LINE_CHANNEL, "U-a", NOW)
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(provider.plans), 1)
        plan = provider.plans[0]
        expected_departures = tuple(
            date(2026, 12, 15) + timedelta(days=offset) for offset in range(9)
        )
        self.assertEqual(plan.departure_dates, expected_departures)
        self.assertEqual(
            plan.return_date(expected_departures[0]), date(2026, 12, 20)
        )
        self.assertEqual(
            plan.return_date(expected_departures[-1]), date(2026, 12, 28)
        )
        self.assertIn(
            "回程 2026-12-20", message_text_content(line.push_requests[0][1][0])
        )

    async def test_AC4_personal_dates_win_across_days_until_reset(self) -> None:
        service, provider, line = self.make_service()
        await self.send_slash(service, "r1", "U-a", "/dates 2027-02-08 2027-02-21")
        service._clock = lambda: datetime(
            2027, 1, 2, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        criteria = service.effective_criteria(line_recipient("U-a"))
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 2, 21))
        await self.send_slash(service, "r2", "U-a", "/reset")
        reset_text = line.reply_requests[-1][1][0].text
        self.assertIn("2027-01-03", reset_text)
        self.assertIn("2027-01-16", reset_text)
        self.assertEqual(provider.plans, [])
        self.assertEqual(self.store.search_count(NOW.date()), 0)


class GroupedDailyRunTests(ServiceTestsBase):
    async def test_AC8_daily_push_groups_by_full_effective_criteria(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b", "U-c"),
        )
        self.store.save_user_search_settings("line:U-a",
            UserSearchSettings(
                destination="KIX",
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                destination="FUK",
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings("line:U-c",
            UserSearchSettings(
                destination="KIX",
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [(plan.destination, plan.trip_days) for plan in provider.plans],
            [("KIX", 8), ("FUK", 6)],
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
        self.assertIn(
            "TPE ⇄ KIX", message_text_content(by_recipient["U-a"])
        )
        self.assertIn(
            "回程 2027-02-15", message_text_content(by_recipient["U-a"])
        )
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(by_recipient["U-b"])
        )
        self.assertIn(
            "回程 2027-02-13", message_text_content(by_recipient["U-b"])
        )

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
        self.store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                destination="FUK",
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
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
            if plan.trip_days == 6:
                raise RuntimeError("blocked")
            return results_for_plan(plan)

        provider = PlanAwareProvider(behavior)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            line_user_ids=("U-a", "U-b"),
        )
        self.store.save_user_search_settings("line:U-a",
            UserSearchSettings(
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "notified_partial"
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
        for user_id in ("U-a", "U-c"):
            self.store.save_user_search_settings(
                user_id,
                UserSearchSettings(
                    trip_days=8,
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
                NOW,
            )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        line.fail_push_request_at = 1
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "notified_partial"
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
        self.store.save_user_search_settings("line:U-a",
            UserSearchSettings(
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "notified_partial"
        )
        self.assertEqual([plan.trip_days for plan in provider.plans], [8])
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
        self.store.save_user_search_settings("line:U-a",
            UserSearchSettings(
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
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
            self.store.schedule_status(NOW.date()), "quota_exhausted"
        )
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])

    async def test_AC6b_multi_group_status_matrix(self) -> None:
        async def run_case(behavior, *, expected, push_expected):
            self.store.close()
            self.store = NotificationStore(":memory:")
            provider = PlanAwareProvider(behavior)
            service, provider, line = self.make_service(
                provider,  # type: ignore[arg-type]
                line_user_ids=("U-a", "U-b"),
            )
            self.store.save_user_search_settings("line:U-a",
                UserSearchSettings(
                    trip_days=8,
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
                NOW,
            )
            self.store.save_user_search_settings("line:U-b",
                UserSearchSettings(
                    trip_days=6,
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
                NOW,
            )
            result = await service.run_daily_search(NOW)
            self.assertEqual(result.status, expected)
            self.assertEqual(
                self.store.schedule_status(NOW.date()), expected
            )
            self.assertEqual(bool(line.push_requests), push_expected)

        def all_no_results(plan):
            return tuple(
                make_date_result(departure_date, status="no_results")
                for departure_date in plan.departure_dates
            )

        def all_errors(plan):
            raise RuntimeError("blocked")

        def mixed_failure(plan):
            if plan.trip_days == 8:
                raise RuntimeError("blocked")
            return all_no_results(plan)

        await run_case(all_no_results, expected="no_matches", push_expected=False)
        await run_case(all_errors, expected="provider_error", push_expected=False)
        await run_case(
            mixed_failure, expected="delivery_error", push_expected=False
        )

    async def test_AC6b_failed_dates_in_one_group_marks_notified_partial(
        self,
    ) -> None:
        def behavior(plan):
            if plan.trip_days == 8:
                return (
                    make_date_result(
                        date(2027, 2, 8),
                        return_date=date(2027, 2, 15),
                        offers=(
                            make_offer(
                                departure_date=date(2027, 2, 8),
                                return_date=date(2027, 2, 15),
                            ),
                        ),
                    ),
                    make_date_result(
                        date(2027, 2, 9),
                        return_date=date(2027, 2, 16),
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
        self.store.save_user_search_settings("line:U-a",
            UserSearchSettings(
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        self.store.save_user_search_settings("line:U-b",
            UserSearchSettings(
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified_partial")
        self.assertEqual(len(line.push_requests), 2)
        self.assertTrue(
            any(
                "部分日期查價失敗" in message_text_content(messages[0])
                for _, messages in line.push_requests
            )
        )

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
        for user_id in ("U-a", "U-b"):
            self.store.save_user_search_settings(
                user_id,
                UserSearchSettings(
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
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
        self.store.save_user_search_settings("line:U-a",
            UserSearchSettings(
                destination="KIX",
                trip_days=6,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            NOW,
        )
        provider.release.set()
        await asyncio.wait_for(asyncio.gather(first, daily), timeout=2)
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(provider.plans[1].destination, "FUK")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-b"],
        )
        for _, messages in line.push_requests:
            text = message_text_content(messages[0])
            self.assertIn("TPE ⇄ FUK", text)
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
            provider.plans[1].departure_dates[0], date(2026, 12, 16)
        )
        self.assertEqual(
            provider.plans[1].departure_dates[-1], date(2026, 12, 24)
        )
        self.assertEqual(
            self.store.search_count(date(2026, 12, 14)), 1
        )
        self.assertEqual(
            self.store.search_count(date(2026, 12, 15)), 1
        )
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(
            self.store.schedule_status(date(2026, 12, 14)), "interrupted"
        )
        self.assertEqual(
            self.store.schedule_status(date(2026, 12, 15)), "notified"
        )
        again = await service.run_daily_search(
            datetime(
                2026, 12, 15, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
            )
        )
        self.assertEqual(again.status, "already_run")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(len(line.push_requests), 1)

    async def test_AC6b_single_group_existing_statuses_unchanged(self) -> None:
        provider = PlanAwareProvider(results_for_plan)
        service, _, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        service.format_push_messages = lambda channel, outcome: ()  # type: ignore[method-assign]
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "message_too_long")
        self.assertEqual(line.push_requests, [])

        self.store.close()
        self.store = NotificationStore(":memory:")
        unconfigured = FakeFlightProvider(configured=False)
        service, _, line = self.make_service(
            unconfigured,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "source_unconfigured")
        self.assertEqual(
            self.store.schedule_status(NOW.date()), "source_unconfigured"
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

        provider = FakeFlightProvider()
        service, provider, line = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        service._clock = lambda: datetime(
            2027, 3, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        await service.handle_immediate_query(ReplyTarget("r2"), line_recipient("U-a"))
        self.assertEqual(
            line.reply_requests[0][1][0].text, NO_PUSH_CONTENT_MESSAGE
        )
        self.assertEqual(line.push_requests, [])
        self.assertEqual(provider.plans, [])

    async def test_AC7b_concurrent_same_trip_days_shares_one_search(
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

    async def test_AC7c_concurrent_different_trip_days_searches_both(
        self,
    ) -> None:
        provider = GatedPlanProvider(results_for_plan)
        service, provider, line = self.make_service(
            provider,  # type: ignore[arg-type]
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            line_user_ids=("U-a", "U-b"),
        )
        await self.send_slash(service, "r0", "U-a", "/days 8")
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
            [plan.trip_days for plan in provider.plans], [8, 6]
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


if __name__ == "__main__":
    unittest.main()
