from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.models import UserSearchSettings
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
                {
                    "schedule_runs",
                    "webhook_events",
                    "source_budget_daily",
                    "user_search_settings",
                    "telegram_poll_state",
                },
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
                3,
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
                {
                    "schedule_runs",
                    "webhook_events",
                    "source_budget_daily",
                    "user_search_settings",
                    "telegram_poll_state",
                },
            )
            self.assertEqual(
                int(
                    store._connection.execute("PRAGMA user_version").fetchone()[0]
                ),
                3,
            )
        finally:
            store.close()


class UserSearchSettingsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_AC1_saves_reads_clears_and_persists_per_user(self) -> None:
        store = NotificationStore(self.path)
        try:
            self.assertEqual(
                store.get_user_search_settings("U-a"), UserSearchSettings()
            )
            store.save_user_search_settings(
                "U-a",
                UserSearchSettings(
                    destination="KIX",
                    trip_days=8,
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
                self.now,
            )
            store.save_user_search_settings(
                "U-b", UserSearchSettings(destination="NRT"), self.now
            )
            self.assertEqual(
                store.get_user_search_settings("U-a"),
                UserSearchSettings(
                    destination="KIX",
                    trip_days=8,
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
            )
            self.assertEqual(
                store.get_user_search_settings("U-b"),
                UserSearchSettings(destination="NRT"),
            )
        finally:
            store.close()

        reopened = NotificationStore(self.path)
        try:
            self.assertEqual(
                reopened.get_user_search_settings("U-a").destination, "KIX"
            )
            reopened.clear_user_search_settings("U-a")
            self.assertEqual(
                reopened.get_user_search_settings("U-a"), UserSearchSettings()
            )
            self.assertEqual(
                reopened.get_user_search_settings("U-b").destination, "NRT"
            )
        finally:
            reopened.close()

    def test_rejects_invalid_settings_at_save(self) -> None:
        store = NotificationStore(self.path)
        try:
            invalid = (
                UserSearchSettings(destination="fuk"),
                UserSearchSettings(destination="TP1"),
                UserSearchSettings(trip_days=1),
                UserSearchSettings(trip_days=15),
                UserSearchSettings(trip_days=True),
                UserSearchSettings(date_start=date(2027, 2, 8)),
                UserSearchSettings(
                    date_start=date(2027, 2, 9), date_end=date(2027, 2, 8)
                ),
                UserSearchSettings(
                    date_start=date(2027, 2, 8), date_end=date(2027, 2, 22)
                ),
            )
            for settings in invalid:
                with self.subTest(settings=settings):
                    with self.assertRaises(ValueError):
                        store.save_user_search_settings("U-bad", settings, self.now)
            self.assertEqual(
                store.get_user_search_settings("U-bad"), UserSearchSettings()
            )
        finally:
            store.close()

    def test_invalid_stored_fields_are_ignored_with_warnings(self) -> None:
        store = NotificationStore(self.path)
        try:
            with store._lock:
                store._connection.execute(
                    "INSERT INTO user_search_settings "
                    "(user_id, destination, trip_days, date_start, date_end, updated_at) "
                    "VALUES ('U-bad', 'bad', 99, '2027-02-08', '2027-02-22', ?)",
                    (self.now.isoformat(),),
                )
            with self.assertLogs("travelbot.store", level="WARNING") as logs:
                settings = store.get_user_search_settings("U-bad")
            self.assertEqual(settings, UserSearchSettings())
            self.assertTrue(
                any("invalid stored destination" in line for line in logs.output)
            )
            self.assertTrue(
                any("invalid stored trip_days" in line for line in logs.output)
            )
            self.assertTrue(
                any("invalid stored date range" in line for line in logs.output)
            )
        finally:
            store.close()

    def test_telegram_offset_persists_across_reopen(self) -> None:
        store = NotificationStore(self.path)
        try:
            self.assertEqual(store.get_telegram_offset(), 0)
            store.save_telegram_offset(42, self.now)
            self.assertEqual(store.get_telegram_offset(), 42)
        finally:
            store.close()
        reopened = NotificationStore(self.path)
        try:
            self.assertEqual(reopened.get_telegram_offset(), 42)
        finally:
            reopened.close()

    def test_channel_qualified_keys_are_independent(self) -> None:
        # AC-7: a LINE user and a Telegram chat that share a raw id must not
        # collide, because the storage key is channel-qualified.
        store = NotificationStore(self.path)
        try:
            store.save_user_search_settings(
                "line:123", UserSearchSettings(destination="KIX"), self.now
            )
            store.save_user_search_settings(
                "telegram:123", UserSearchSettings(destination="NRT"), self.now
            )
            self.assertEqual(
                store.get_user_search_settings("line:123").destination, "KIX"
            )
            self.assertEqual(
                store.get_user_search_settings("telegram:123").destination, "NRT"
            )
            store.clear_user_search_settings("line:123")
            self.assertEqual(
                store.get_user_search_settings("line:123"), UserSearchSettings()
            )
            self.assertEqual(
                store.get_user_search_settings("telegram:123").destination, "NRT"
            )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
