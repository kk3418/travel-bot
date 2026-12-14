from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
)
from travelbot.models import SearchOutcome
from travelbot.service import (
    GLOBAL_ERROR_MESSAGE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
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
        **settings_overrides,
    ) -> tuple[TravelBotService, FakeFlightProvider, FakeLineClient]:
        settings = make_settings(self.root, **settings_overrides)
        provider = provider or FakeFlightProvider()
        line = line or FakeLineClient()
        service = TravelBotService(
            settings,
            provider,
            line,
            self.store,
            clock=lambda: NOW,
        )
        return service, provider, line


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
            date_end=date(2027, 2, 9),
        )
        outcome = await service.search()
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
            date_end=date(2027, 2, 9),
        )
        outcome = await service.search()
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
            date_end=date(2027, 2, 8),
            daily_search_limit=3,
        )
        for _ in range(3):
            service._cache = None
            outcome = await service.search(manual=True)
            self.assertEqual(outcome.status, "results")
        service._cache = None
        exhausted = await service.search(manual=True)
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
            date_end=date(2027, 2, 8),
            daily_search_limit=1,
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        self.assertEqual(len(provider.plans), 1)
        manual = await service.search(manual=True)
        self.assertEqual(manual.status, "results")
        self.assertEqual(len(provider.plans), 1)
        service._cache = None
        exhausted = await service.search(manual=True)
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
            date_end=date(2027, 2, 8),
        )
        manual = await service.search(manual=True)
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
            date_end=date(2027, 2, 9),
        )
        first = await service.search(manual=True)
        self.assertEqual(first.status, "results")
        self.assertEqual(first.failed_dates, (date(2027, 2, 9),))
        first_messages = service.format_outcome_messages(first)
        second = await service.search(manual=True)
        self.assertIs(second, first)
        second_messages = service.format_outcome_messages(second)
        self.assertEqual(
            [(message.text, message.flex) for message in first_messages],
            [(message.text, message.flex) for message in second_messages],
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
            date_end=date(2027, 2, 8),
        )
        first = await service.search(manual=True)
        self.assertEqual(first.status, "no_results")
        provider.results = (
            make_date_result(
                date(2027, 2, 8),
                offers=(make_offer(),),
            ),
        )
        second = await service.search(manual=True)
        self.assertEqual(second.status, "results")
        third = await service.search(manual=True)
        self.assertEqual(third.status, "results")
        self.assertEqual(len(provider.plans), 2)
        self.assertEqual(self.store.search_count(NOW.date()), 2)

    async def test_provider_error_is_not_cached(self) -> None:
        provider = FakeFlightProvider(error=RuntimeError("blocked"))
        service, provider, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 8),
        )
        first = await service.search(manual=True)
        self.assertEqual(first.status, "error")
        provider.error = None
        provider.results = (
            make_date_result(
                date(2027, 2, 8),
                offers=(make_offer(),),
            ),
        )
        second = await service.search(manual=True)
        self.assertEqual(second.status, "results")
        third = await service.search(manual=True)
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
            date_end=date(2027, 2, 8),
        )
        first = await service.search(manual=True)
        self.assertEqual(first.status, "results")
        service._clock = lambda: datetime(
            2026, 12, 15, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        second = await service.search(manual=True)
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
            date_end=date(2027, 2, 8),
        )
        clock = [
            datetime(2026, 12, 14, 23, 59, 50, tzinfo=ZoneInfo("Asia/Taipei"))
        ]
        service._clock = lambda: clock[0]
        first = asyncio.create_task(service.search(manual=True))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        second = asyncio.create_task(service.search(manual=True))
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
            date_end=date(2027, 2, 8),
        )
        first = await first_service.search(manual=True)
        self.assertEqual(first.status, "results")
        second_service, _, _ = self.make_service(
            provider,
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 8),
        )
        second = await second_service.search(manual=True)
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
            date_end=date(2027, 2, 8),
            daily_search_limit=1,
        )
        first = await service.search(manual=True)
        self.assertEqual(first.status, "results")
        second = await service.search(manual=True)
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
            date_end=date(2027, 2, 8),
            daily_search_limit=1,
        )
        self.assertTrue(
            self.store.claim_search(NOW.date(), NOW, daily_limit=1)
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
            date_end=date(2027, 2, 8),
            daily_search_limit=1,
        )
        first = await service.search(manual=True)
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
            date_end=date(2027, 2, 8),
        )
        first = asyncio.create_task(service.search())
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        second = asyncio.create_task(service.search())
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
            date_end=date(2027, 2, 8),
        )
        first = asyncio.create_task(service.search())
        await asyncio.wait_for(provider.first_started.wait(), timeout=1)
        second = asyncio.create_task(service.search())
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
            date_end=date(2027, 2, 9),
        )
        service._clock = lambda: datetime(
            2027, 3, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")
        )
        outcome = await service.search()
        self.assertEqual(outcome.status, "no_results")
        self.assertEqual(provider.plans, [])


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
            date_end=date(2027, 2, 8),
        )
        outcome = await service.search()
        messages = service.format_push_messages(outcome)
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(messages[0].offers), 1)
        self.assertIsNotNone(messages[0].flex)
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
            date_end=date(2027, 2, 9),
        )
        outcome = await service.search()
        messages = service.format_push_messages(outcome)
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
        messages = service.format_outcome_messages(outcome)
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
            date_end=date(2027, 2, 16),
        )
        outcome = await service.search()
        messages = service.format_push_messages(outcome)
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
                messages = service.format_outcome_messages(outcome)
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
            date_end=date(2027, 2, 8),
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
            date_end=date(2027, 2, 8),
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
            date_end=date(2027, 2, 8),
            line_allowed_user_ids=(),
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
            date_end=date(2027, 2, 8),
            line=FakeLineClient(configured=False),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "line_unconfigured")
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])
        self.assertIsNone(self.store.schedule_status(NOW.date()))

    async def test_immediate_query_replies_with_same_content(self) -> None:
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
            date_end=date(2027, 2, 8),
        )
        await service.handle_immediate_query("reply-token", "user-id")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(line.reply_requests[0][0], "reply-token")
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(line.reply_requests[0][1][0])
        )

    async def test_second_immediate_query_replies_from_cache(self) -> None:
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
            date_end=date(2027, 2, 8),
        )
        await service.handle_immediate_query("reply-1", "U-a")
        await service.handle_immediate_query("reply-2", "U-b")
        self.assertEqual(len(line.reply_requests), 2)
        self.assertEqual(len(provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)
        first = line.reply_requests[0][1][0]
        second = line.reply_requests[1][1][0]
        self.assertEqual((first.text, first.flex), (second.text, second.flex))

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
            date_end=date(2027, 2, 8),
            daily_search_limit=3,
        )
        for _ in range(3):
            service._cache = None
            await service.search(manual=True)
        service._cache = None
        await service.handle_immediate_query("reply-token", "user-id")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUOTA_EXHAUSTED_MESSAGE
        )
        self.assertEqual(len(provider.plans), 3)
        self.assertEqual(self.store.search_count(NOW.date()), 3)

    async def test_daily_push_sends_same_carousel_to_each_allowlisted_user(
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
            date_end=date(2027, 2, 8),
            line_allowed_user_ids=("U-a", "U-b"),
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests], ["U-a", "U-b"]
        )
        first_messages = line.push_requests[0][1]
        second_messages = line.push_requests[1][1]
        self.assertEqual(
            [(message.text, message.flex) for message in first_messages],
            [(message.text, message.flex) for message in second_messages],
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
            date_end=date(2027, 2, 8),
            line_allowed_user_ids=("U-a", "U-b"),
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
            date_end=date(2027, 2, 8),
        )
        line.fail_push_request_at = 1
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "delivery_error")
        self.assertTrue(
            any(
                record.levelname == "WARNING"
                and "push batch" in record.getMessage()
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
            date_end=date(2027, 2, 9),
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
            date_end=date(2027, 2, 8),
            line_allowed_user_ids=("U-a", "U-b"),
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
            date_end=date(2027, 2, 8),
        )
        await service.handle_follow("follow-reply")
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
            await service.handle_follow("follow-reply")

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
            date_end=date(2027, 2, 8),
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
            date_end=date(2027, 2, 8),
        )
        task = asyncio.create_task(service.run_daily_search(NOW))
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        self.store.close()
        self.store = NotificationStore(":memory:")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_fast_reply_failure_falls_back_to_push(self) -> None:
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
            date_end=date(2027, 2, 8),
        )
        line.fail_reply_request_at = 1
        await service.handle_immediate_query("reply-token", "user-id")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(len(line.push_requests), 1)
        self.assertEqual(len(line.pushes), 1)
        self.assertIn("TPE ⇄ FUK", message_text_content(line.pushes[0][1]))

    async def test_slow_query_pushes_ack_and_result(self) -> None:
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
            date_end=date(2027, 2, 8),
        )
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0.0):
            task = asyncio.create_task(
                service.handle_immediate_query("reply-token", "user-id")
            )
            await asyncio.wait_for(provider.started.wait(), timeout=1)
            provider.release.set()
            await asyncio.wait_for(task, timeout=2)
        self.assertEqual(len(line.reply_requests), 0)
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(
            line.push_requests[0][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(line.push_requests[1][1][0])
        )

    async def test_slow_query_ack_failure_still_pushes_results(self) -> None:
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
            date_end=date(2027, 2, 8),
        )
        line.fail_push_request_at = 1
        with patch("travelbot.service.REPLY_TIMEOUT_SECONDS", 0.0):
            task = asyncio.create_task(
                service.handle_immediate_query("reply-token", "user-id")
            )
            await asyncio.wait_for(provider.started.wait(), timeout=1)
            provider.release.set()
            await asyncio.wait_for(task, timeout=2)
        self.assertEqual(len(line.push_requests), 2)
        self.assertEqual(len(line.pushes), 1)
        self.assertIn("TPE ⇄ FUK", message_text_content(line.pushes[0][1]))


if __name__ == "__main__":
    unittest.main()
