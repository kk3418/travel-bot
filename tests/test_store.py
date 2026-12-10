from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.store import NotificationStore


class NotificationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = NotificationStore(Path(self.temp_dir.name) / "state.sqlite3")
        self.now = datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def test_schedule_attempt_is_claimed_only_once_per_local_day(self) -> None:
        local_date = date(2026, 12, 9)
        self.assertTrue(self.store.claim_schedule_run(local_date, self.now))
        self.assertFalse(self.store.claim_schedule_run(local_date, self.now))
        self.store.finish_schedule_run(local_date, "source_unconfigured", self.now)
        self.assertEqual(self.store.schedule_status(local_date), "source_unconfigured")

    def test_notified_price_keeps_historical_lowest(self) -> None:
        self.store.record_notified("itinerary", 10000, self.now)
        self.store.record_notified("itinerary", 11000, self.now)
        self.assertEqual(self.store.lowest_notified_price("itinerary"), 10000)
        self.store.record_notified("itinerary", 9000, self.now)
        self.assertEqual(self.store.lowest_notified_price("itinerary"), 9000)

    def test_webhook_event_is_idempotent(self) -> None:
        self.assertTrue(self.store.claim_webhook_event("event-1", self.now))
        self.assertFalse(self.store.claim_webhook_event("event-1", self.now))

    def test_budget_limits_and_usage_are_atomic_and_persistent(self) -> None:
        local_date = self.now.date()
        self.assertTrue(self.store.claim_manual_query(local_date, self.now))
        self.assertTrue(self.store.claim_manual_query(local_date, self.now))
        self.assertTrue(self.store.claim_manual_query(local_date, self.now))
        self.assertFalse(self.store.claim_manual_query(local_date, self.now))
        self.assertTrue(self.store.reserve_upstream_requests(local_date, 39, self.now))
        self.assertFalse(self.store.reserve_upstream_requests(local_date, 2, self.now))
        self.assertEqual(self.store.budget_usage(local_date), (39, 3))
        self.store.close()
        self.store = NotificationStore(Path(self.temp_dir.name) / "state.sqlite3")
        self.assertEqual(self.store.budget_usage(local_date), (39, 3))
        self.assertFalse(self.store.claim_manual_query(local_date, self.now))

    def test_schedule_route_statuses_are_upserted(self) -> None:
        from travelbot.models import RouteSearchResult

        local_date = self.now.date()
        result = RouteSearchResult("monitor", "TPE", "KIX", "error", error_message="boom")
        self.store.record_schedule_route_statuses(local_date, (result,), self.now)
        self.assertEqual(
            self.store.schedule_route_statuses(local_date),
            (("monitor", "TPE", "KIX", "error", "boom"),),
        )
        self.store.record_schedule_route_statuses(
            local_date,
            (RouteSearchResult("monitor", "TPE", "KIX", "ok"),),
            self.now,
        )
        self.assertEqual(
            self.store.schedule_route_statuses(local_date),
            (("monitor", "TPE", "KIX", "ok", ""),),
        )


if __name__ == "__main__":
    unittest.main()
