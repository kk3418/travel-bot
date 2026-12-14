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
        self.now = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def store(self) -> NotificationStore:
        return NotificationStore(self.path)

    def test_schedule_attempt_is_claimed_only_once_per_local_day(self) -> None:
        store = self.store()
        try:
            local_date = date(2026, 12, 14)
            self.assertTrue(store.claim_schedule_run(local_date, self.now))
            self.assertFalse(store.claim_schedule_run(local_date, self.now))
            store.finish_schedule_run(local_date, "notified", self.now)
            self.assertEqual(store.schedule_status(local_date), "notified")
        finally:
            store.close()

    def test_interrupted_schedule_can_be_reclaimed(self) -> None:
        store = self.store()
        try:
            local_date = date(2026, 12, 14)
            self.assertTrue(store.claim_schedule_run(local_date, self.now))
            store.finish_schedule_run(local_date, "interrupted", self.now)
            self.assertTrue(store.claim_schedule_run(local_date, self.now))
            store.finish_schedule_run(local_date, "notified", self.now)
            self.assertFalse(store.claim_schedule_run(local_date, self.now))
        finally:
            store.close()

    def test_webhook_event_is_idempotent(self) -> None:
        store = self.store()
        try:
            self.assertTrue(store.claim_webhook_event("event-1", self.now))
            self.assertFalse(store.claim_webhook_event("event-1", self.now))
        finally:
            store.close()

    def test_shared_search_quota_is_atomic_and_persistent(self) -> None:
        store = self.store()
        local_date = self.now.date()
        try:
            for expected in (1, 2, 3):
                self.assertTrue(
                    store.claim_search(local_date, self.now, daily_limit=3)
                )
                self.assertEqual(store.search_count(local_date), expected)
            self.assertFalse(
                store.claim_search(local_date, self.now, daily_limit=3)
            )
            self.assertEqual(store.search_count(local_date), 3)
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertFalse(
                reopened.claim_search(local_date, self.now, daily_limit=3)
            )
            self.assertEqual(reopened.search_count(local_date), 3)
        finally:
            reopened.close()

    def test_legacy_database_is_reset_with_all_data_discarded(self) -> None:
        connection = sqlite3.connect(self.path)
        with connection:
            connection.executescript(LEGACY_SCHEMA)
            connection.execute(
                "INSERT INTO notified_offers VALUES ('itinerary', 9000, '2026-12-13')"
            )
            connection.execute(
                "INSERT INTO schedule_route_runs VALUES "
                "('2026-12-14', 'tokyo-5-days', 'TPE', 'NRT', 'ok', NULL, '2026-12-14')"
            )
            connection.execute(
                "INSERT INTO source_budget_daily VALUES ('2026-12-14', 40, 3, '2026-12-14')"
            )
        connection.close()

        with self.assertLogs("travelbot.store", level="WARNING") as logs:
            store = self.store()
        self.assertTrue(
            any("Resetting database schema" in line for line in logs.output)
        )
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
            columns = {
                row[1]
                for row in store._connection.execute(
                    "PRAGMA table_info(source_budget_daily)"
                )
            }
            self.assertEqual(columns, {"local_date", "manual_queries", "updated_at"})
            self.assertEqual(
                int(
                    store._connection.execute("PRAGMA user_version").fetchone()[0]
                ),
                2,
            )
            # The day's discarded quota resets with the data.
            self.assertTrue(store.claim_search(self.now.date(), self.now))
            self.assertTrue(store.claim_schedule_run(self.now.date(), self.now))
            self.assertFalse(store.claim_schedule_run(self.now.date(), self.now))
        finally:
            store.close()

    def test_fresh_database_has_current_schema(self) -> None:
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
            self.assertEqual(
                int(
                    store._connection.execute("PRAGMA user_version").fetchone()[0]
                ),
                2,
            )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
