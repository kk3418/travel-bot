from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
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

    async def test_manual_quota_is_three_per_day(self) -> None:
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
        for _ in range(3):
            outcome = await service.search(manual=True)
            self.assertEqual(outcome.status, "results")
        exhausted = await service.search(manual=True)
        self.assertEqual(exhausted.status, "quota_exhausted")
        self.assertEqual(len(provider.plans), 3)

    async def test_scheduled_search_does_not_consume_manual_quota(self) -> None:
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
        for _ in range(4):
            outcome = await service.search(manual=False)
            self.assertEqual(outcome.status, "results")
        self.assertEqual(
            (await service.search(manual=True)).status, "results"
        )
        self.assertEqual(
            (await service.search(manual=True)).status, "results"
        )
        self.assertEqual(
            (await service.search(manual=True)).status, "results"
        )
        self.assertEqual(
            (await service.search(manual=True)).status, "quota_exhausted"
        )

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

    async def test_line_unconfigured_skips_before_search(self) -> None:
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
            line_user_id="",
        )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "line_unconfigured")
        self.assertEqual(provider.plans, [])
        self.assertEqual(line.push_requests, [])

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
        )
        for _ in range(3):
            await service.search(manual=True)
        await service.handle_immediate_query("reply-token", "user-id")
        self.assertEqual(len(line.reply_requests), 1)
        self.assertEqual(
            line.reply_requests[0][1][0].text, QUOTA_EXHAUSTED_MESSAGE
        )
        self.assertEqual(len(provider.plans), 3)


if __name__ == "__main__":
    unittest.main()
