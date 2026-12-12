from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.store import NotificationStore


LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_runs (
    local_date TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notified_offers (
    identity TEXT PRIMARY KEY,
    lowest_price_twd INTEGER NOT NULL,
    last_notified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_budget_daily (
    local_date TEXT PRIMARY KEY,
    upstream_requests INTEGER NOT NULL DEFAULT 0,
    manual_queries INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_route_runs (
    local_date TEXT NOT NULL,
    monitor_id TEXT NOT NULL,
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    status TEXT NOT NULL,
    error_message TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(local_date, monitor_id, origin, destination)
);
"""


class NotificationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 9, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def store(self) -> NotificationStore:
        return NotificationStore(self.path)

    def test_schedule_attempt_is_claimed_only_once_per_local_day(self) -> None:
        store = self.store()
        try:
            local_date = date(2026, 12, 9)
            self.assertTrue(store.claim_schedule_run(local_date, self.now))
            self.assertFalse(store.claim_schedule_run(local_date, self.now))
            store.finish_schedule_run(local_date, "source_unconfigured", self.now)
            self.assertEqual(store.schedule_status(local_date), "source_unconfigured")
        finally:
            store.close()

    def test_webhook_event_is_idempotent(self) -> None:
        store = self.store()
        try:
            self.assertTrue(store.claim_webhook_event("event-1", self.now))
            self.assertFalse(store.claim_webhook_event("event-1", self.now))
        finally:
            store.close()

    def test_budget_limits_and_usage_are_atomic_and_persistent(self) -> None:
        store = self.store()
        local_date = self.now.date()
        try:
            self.assertTrue(store.claim_manual_query(local_date, self.now))
            self.assertTrue(store.claim_manual_query(local_date, self.now))
            self.assertTrue(store.claim_manual_query(local_date, self.now))
            self.assertFalse(store.claim_manual_query(local_date, self.now))
            self.assertTrue(store.reserve_upstream_requests(local_date, 39, self.now))
            self.assertFalse(store.reserve_upstream_requests(local_date, 2, self.now))
            self.assertEqual(store.budget_usage(local_date), (39, 3))
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertEqual(reopened.budget_usage(local_date), (39, 3))
            self.assertFalse(reopened.claim_manual_query(local_date, self.now))
        finally:
            reopened.close()

    def test_legacy_database_is_reset_with_all_data_discarded(self) -> None:
        # A pre-overhaul database file: five tables, dedup history, a route
        # log keyed by the removed monitor id, and real claimed state.
        connection = sqlite3.connect(self.path)
        with connection:
            connection.executescript(LEGACY_SCHEMA)
            connection.execute(
                "INSERT INTO notified_offers VALUES ('itinerary', 9000, '2026-12-08')"
            )
            connection.execute(
                "INSERT INTO schedule_route_runs VALUES "
                "('2026-12-09', 'tokyo-5-days', 'TPE', 'NRT', 'ok', NULL, '2026-12-09')"
            )
            connection.execute(
                "INSERT INTO source_budget_daily VALUES ('2026-12-09', 40, 3, '2026-12-09')"
            )
        connection.close()

        store = self.store()
        try:
            tables = {
                row[0]
                for row in store._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            # Legacy tables are gone; only the redesigned schema remains.
            self.assertNotIn("notified_offers", tables)
            self.assertNotIn("schedule_route_runs", tables)
            self.assertEqual(
                tables,
                {"schedule_runs", "webhook_events", "source_budget_daily"},
            )
            # The day's discarded budget resets with the data.
            self.assertEqual(store.budget_usage(self.now.date()), (0, 0))
            # Claim semantics survive the reset.
            self.assertTrue(store.claim_schedule_run(self.now.date(), self.now))
            self.assertFalse(store.claim_schedule_run(self.now.date(), self.now))
        finally:
            store.close()

    def test_fresh_database_is_created_without_any_reset(self) -> None:
        store = self.store()
        try:
            tables = {
                row[0]
                for row in store._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertEqual(
                tables,
                {"schedule_runs", "webhook_events", "source_budget_daily"},
            )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
