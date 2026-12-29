from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers import seed_notify_setting
from travelbot.models import UserNotifySettings, UserSearchSettings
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

    def test_webhook_event_is_idempotent(self) -> None:
        store = self.store()
        try:
            self.assertTrue(store.claim_webhook_event("event-1", self.now))
            self.assertFalse(store.claim_webhook_event("event-1", self.now))
        finally:
            store.close()

    def test_per_user_rate_limit_is_atomic_and_persistent(self) -> None:
        store = self.store()
        try:
            for _ in range(3):
                self.assertEqual(
                    store.claim_search(
                        self.now,
                        user_key="line:U-a",
                        max_queries=3,
                        window_minutes=60,
                    ),
                    "claimed",
                )
            self.assertEqual(
                store.claim_search(
                    self.now,
                    user_key="line:U-a",
                    max_queries=3,
                    window_minutes=60,
                ),
                "rate_limited",
            )
            # Another user's window is independent of the exhausted one.
            self.assertEqual(
                store.claim_search(
                    self.now,
                    user_key="line:U-b",
                    max_queries=3,
                    window_minutes=60,
                ),
                "claimed",
            )
            # Unattributed (system) searches are recorded but never limited.
            self.assertEqual(
                store.claim_search(
                    self.now,
                    user_key=None,
                    max_queries=1,
                    window_minutes=60,
                ),
                "claimed",
            )
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertEqual(
                reopened.claim_search(
                    self.now,
                    user_key="line:U-a",
                    max_queries=3,
                    window_minutes=60,
                ),
                "rate_limited",
            )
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
                    "webhook_events",
                    "user_search_settings",
                    "telegram_poll_state",
                    "registered_recipients",
                    "search_events",
                    "app_metadata",
                    "user_airline_settings",
                    "user_notify_settings",
                    "user_push_settings",
                    "user_push_slot_state",
                    "line_web_short_tokens",
                    "line_web_long_tokens",
                },
            )
            self.assertEqual(
                int(
                    store._connection.execute("PRAGMA user_version").fetchone()[0]
                ),
                3,
            )
            # The discarded rate events reset with the data.
            self.assertEqual(
                store.claim_search(
                    self.now,
                    user_key="line:U-a",
                    max_queries=10,
                    window_minutes=60,
                ),
                "claimed",
            )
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
                    "webhook_events",
                    "user_search_settings",
                    "telegram_poll_state",
                    "registered_recipients",
                    "search_events",
                    "app_metadata",
                    "user_airline_settings",
                    "user_notify_settings",
                    "user_push_settings",
                    "user_push_slot_state",
                    "line_web_short_tokens",
                    "line_web_long_tokens",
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
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 3, 21),
                    airlines=("JL", "CI"),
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
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 3, 21),
                    airlines=("CI", "JL"),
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
            # Clearing overrides observably restores the empty settings state.
            reopened.save_user_search_settings(
                "U-a", UserSearchSettings(), self.now
            )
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
                UserSearchSettings(airlines=()),
                UserSearchSettings(airlines=("CAL",)),
                UserSearchSettings(date_start=date(2027, 2, 8)),
                UserSearchSettings(
                    date_start=date(2027, 2, 9), date_end=date(2027, 2, 8)
                ),
            )
            for settings in invalid:
                with self.subTest(settings=settings):
                    with self.assertRaises(ValueError) as raised:
                        store.save_user_search_settings(
                            "U-bad", settings, self.now
                        )
                    # The store delegates to criteria.normalize_airlines,
                    # whose SearchValidationError subclasses ValueError.
                    self.assertIsInstance(raised.exception, ValueError)
            self.assertEqual(
                store.get_user_search_settings("U-bad"), UserSearchSettings()
            )
        finally:
            store.close()

    def test_airline_normalization_delegates_to_criteria(self) -> None:
        # Saving delegates to criteria.normalize_airlines: lowercase input
        # is upper-cased instead of rejected (live callers pre-normalize,
        # so this only widens the store's own validation), and the raised
        # exception type stays ValueError.
        store = NotificationStore(self.path)
        try:
            store.save_user_search_settings(
                "U-lower",
                UserSearchSettings(airlines=("ci", "BR", "CI")),
                self.now,
            )
            self.assertEqual(
                store.get_user_search_settings("U-lower").airlines,
                ("BR", "CI"),
            )
            with self.assertRaises(ValueError):
                store.save_user_search_settings(
                    "U-bad", UserSearchSettings(airlines=("C!",)), self.now
                )
        finally:
            store.close()

    def test_invalid_stored_fields_are_ignored_with_warnings(self) -> None:
        store = NotificationStore(self.path)
        try:
            with store._lock:
                store._connection.execute(
                    "INSERT INTO user_search_settings "
                    "(user_id, destination, date_start, date_end, updated_at) "
                    "VALUES ('U-bad', 'bad', '2027-02-22', '2027-02-08', ?)",
                    (self.now.isoformat(),),
                )
            with store._lock:
                store._connection.execute(
                    "INSERT INTO user_airline_settings "
                    "(user_id, airlines, updated_at) "
                    "VALUES ('U-bad', '[\"BAD\"]', ?)",
                    (self.now.isoformat(),),
                )
            with self.assertLogs("travelbot.store", level="WARNING") as logs:
                settings = store.get_user_search_settings("U-bad")
            self.assertEqual(settings, UserSearchSettings())
            self.assertTrue(
                any("invalid stored destination" in line for line in logs.output)
            )
            self.assertTrue(
                any("invalid stored airlines" in line for line in logs.output)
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
            # Clearing one channel's overrides observably resets only that
            # channel's stored settings.
            store.save_user_search_settings(
                "line:123", UserSearchSettings(), self.now
            )
            self.assertEqual(
                store.get_user_search_settings("line:123"), UserSearchSettings()
            )
            self.assertEqual(
                store.get_user_search_settings("telegram:123").destination, "NRT"
            )
        finally:
            store.close()


OLD_V3_SCHEMA = """
CREATE TABLE schedule_runs (
    local_date TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE webhook_events (
    event_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE source_budget_daily (
    local_date TEXT PRIMARY KEY,
    manual_queries INTEGER NOT NULL DEFAULT 0,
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
CREATE TABLE telegram_poll_state (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE search_events (
    id INTEGER PRIMARY KEY,
    occurred_at_us INTEGER NOT NULL
);
CREATE INDEX idx_search_events_occurred_at
    ON search_events(occurred_at_us);
CREATE TABLE user_daily_push_state (
    user_id TEXT NOT NULL,
    local_date TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);
PRAGMA user_version = 3;
"""


class RateLimitAndRegistryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def store(self) -> NotificationStore:
        return NotificationStore(self.path)

    def test_AC11_v3_database_keeps_data_and_adds_new_tables(self) -> None:
        connection = sqlite3.connect(self.path)
        with connection:
            connection.executescript(OLD_V3_SCHEMA)
            connection.execute(
                "INSERT INTO user_search_settings VALUES "
                "('line:U-a', 'KIX', 8, '2027-02-08', '2027-02-21', ?)",
                (self.now.isoformat(),),
            )
            connection.execute(
                "INSERT INTO source_budget_daily VALUES ('2026-12-14', 1, ?)",
                (self.now.isoformat(),),
            )
            connection.execute(
                "INSERT INTO webhook_events VALUES ('old-event', ?)",
                (self.now.isoformat(),),
            )
            # One pre-upgrade rate event (no user_key column yet) and one
            # old-style daily push row: both must survive the upgrade.
            connection.execute(
                "INSERT INTO search_events(occurred_at_us) VALUES (?)",
                (int(self.now.timestamp() * 1_000_000),),
            )
            connection.execute(
                "INSERT INTO user_daily_push_state VALUES "
                "('line:U-a', '2026-12-14', 'notified', ?)",
                (self.now.isoformat(),),
            )
        connection.close()

        store = self.store()
        try:
            self.assertEqual(
                int(
                    store._connection.execute("PRAGMA user_version").fetchone()[0]
                ),
                3,
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-a"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 21),
                ),
            )
            event_columns = {
                row[1]
                for row in store._connection.execute(
                    "PRAGMA table_info(search_events)"
                )
            }
            self.assertIn("user_key", event_columns)
            indexes = {
                row[0]
                for row in store._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                    " AND tbl_name = 'search_events'"
                )
            }
            self.assertIn("idx_search_events_user_occurred", indexes)
            # The pre-upgrade event survives with user_key NULL: it counts
            # toward no user's window, and old push rows are untouched.
            self.assertEqual(
                store._connection.execute(
                    "SELECT COUNT(*) FROM search_events"
                    " WHERE user_key IS NULL"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                store.recent_search_count(
                    self.now, 60, user_key="line:U-a"
                ),
                0,
            )
            self.assertEqual(
                store._connection.execute(
                    "SELECT status FROM user_daily_push_state"
                    " WHERE user_id = 'line:U-a'"
                ).fetchone()[0],
                "notified",
            )
            self.assertFalse(store.claim_webhook_event("old-event", self.now))
            tables = {
                row[0]
                for row in store._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertTrue(
                {
                    "registered_recipients",
                    "search_events",
                    "app_metadata",
                    "user_search_settings",
                }.issubset(tables)
            )
            store.register_recipient("line", "U-a", self.now)
            self.assertEqual(store.list_recipients(), (("line", "U-a"),))
        finally:
            store.close()

    def test_AC4_sliding_window_boundary_per_user(self) -> None:
        store = self.store()
        key = "line:U-a"
        try:
            self.assertEqual(
                store.claim_search(
                    self.now, user_key=key, max_queries=2, window_minutes=60
                ),
                "claimed",
            )
            later = self.now + timedelta(minutes=30)
            self.assertEqual(
                store.claim_search(
                    later, user_key=key, max_queries=2, window_minutes=60
                ),
                "claimed",
            )
            self.assertEqual(
                store.claim_search(
                    later, user_key=key, max_queries=2, window_minutes=60
                ),
                "rate_limited",
            )
            self.assertEqual(
                store.recent_search_count(later, 60, user_key=key), 2
            )
            # At t0+60m the first event is exactly at the cutoff and expired.
            boundary = self.now + timedelta(minutes=60)
            self.assertEqual(
                store.recent_search_count(boundary, 60, user_key=key), 1
            )
            self.assertEqual(
                store.claim_search(
                    boundary, user_key=key, max_queries=2, window_minutes=60
                ),
                "claimed",
            )
            self.assertEqual(
                store.recent_search_count(boundary, 60, user_key=key), 2
            )
        finally:
            store.close()

    def test_AC4_rate_limit_events_persist_across_reopen(self) -> None:
        key = "line:U-a"
        store = self.store()
        try:
            for _ in range(2):
                self.assertEqual(
                    store.claim_search(
                        self.now,
                        user_key=key,
                        max_queries=2,
                        window_minutes=60,
                    ),
                    "claimed",
                )
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertEqual(
                reopened.claim_search(
                    self.now + timedelta(minutes=5),
                    user_key=key,
                    max_queries=2,
                    window_minutes=60,
                ),
                "rate_limited",
            )
            self.assertEqual(
                reopened.recent_search_count(self.now, 60, user_key=key), 2
            )
        finally:
            reopened.close()

    def test_AC4_concurrent_claims_never_exceed_max_queries(self) -> None:
        key = "line:U-a"
        store = self.store()
        store.close()
        results: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(10)

        def worker() -> None:
            connection_store = self.store()
            try:
                barrier.wait(timeout=5)
                result = connection_store.claim_search(
                    self.now,
                    user_key=key,
                    max_queries=3,
                    window_minutes=60,
                )
                with lock:
                    results.append(result)
            finally:
                connection_store.close()

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(results), 10)
        self.assertEqual(results.count("claimed"), 3)
        self.assertEqual(results.count("rate_limited"), 7)
        reopened = self.store()
        try:
            self.assertEqual(
                reopened.recent_search_count(self.now, 60, user_key=key), 3
            )
        finally:
            reopened.close()

    def test_AC3_registered_recipients_order_idempotency_and_persistence(
        self,
    ) -> None:
        store = self.store()
        try:
            store.register_recipient("line", "U-a", self.now)
            store.register_recipient("line", "U-b", self.now)
            store.register_recipient("line", "U-a", self.now)
            store.register_recipient("telegram", "123", self.now)
            store.register_recipient("line", "", self.now)
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-a"), ("line", "U-b"), ("telegram", "123")),
            )
            store.save_user_search_settings(
                "line:U-a", UserSearchSettings(destination="KIX"), self.now
            )
            store.unregister_recipient("line", "U-a")
            store.unregister_recipient("line", "U-missing")
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-b"), ("telegram", "123")),
            )
            # Personal settings survive unfollow.
            self.assertEqual(
                store.get_user_search_settings("line:U-a").destination, "KIX"
            )
            # Re-registration appends to the end of the registry.
            store.register_recipient("line", "U-a", self.now)
            self.assertEqual(
                store.list_recipients(),
                (("line", "U-b"), ("telegram", "123"), ("line", "U-a")),
            )
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertEqual(
                reopened.list_recipients(),
                (("line", "U-b"), ("telegram", "123"), ("line", "U-a")),
            )
        finally:
            reopened.close()

    def test_AC5_legacy_import_runs_once_and_merges_existing(self) -> None:
        store = self.store()
        try:
            store.register_recipient("line", "U-existing", self.now)
            self.assertTrue(
                store.import_legacy_recipients_once(
                    ("U-a", "U-existing", "U-b", "U-a"),
                    ("111", "222", "111"),
                    self.now,
                )
            )
            self.assertEqual(
                store.list_recipients(),
                (
                    ("line", "U-existing"),
                    ("line", "U-a"),
                    ("line", "U-b"),
                    ("telegram", "111"),
                    ("telegram", "222"),
                ),
            )
            self.assertFalse(
                store.import_legacy_recipients_once(
                    ("U-late",), ("999",), self.now
                )
            )
            self.assertEqual(
                store.list_recipients(),
                (
                    ("line", "U-existing"),
                    ("line", "U-a"),
                    ("line", "U-b"),
                    ("telegram", "111"),
                    ("telegram", "222"),
                ),
            )
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertFalse(
                reopened.import_legacy_recipients_once(
                    ("U-a",), (), self.now
                )
            )
        finally:
            reopened.close()

    def test_AC5_empty_legacy_import_is_still_marked_done(self) -> None:
        store = self.store()
        try:
            self.assertTrue(
                store.import_legacy_recipients_once((), (), self.now)
            )
            self.assertFalse(
                store.import_legacy_recipients_once(
                    ("U-late",), ("123",), self.now
                )
            )
            self.assertEqual(store.list_recipients(), ())
        finally:
            store.close()
        reopened = self.store()
        try:
            self.assertFalse(
                reopened.import_legacy_recipients_once(
                    ("U-late",), (), self.now
                )
            )
            self.assertEqual(reopened.list_recipients(), ())
        finally:
            reopened.close()


class NotifySettingsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 21, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        self.store = NotificationStore(self.path)

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def test_invalid_stored_values_are_ignored_with_warning(self) -> None:
        with self.store._lock:
            self.store._connection.execute(
                "INSERT INTO user_notify_settings "
                "(user_id, enabled, daily_time, start_date, updated_at) "
                "VALUES ('line:U-bad', 1, '9:00', '2026-12-21', ?)",
                (self.now.isoformat(),),
            )
            self.store._connection.execute(
                "INSERT INTO user_notify_settings "
                "(user_id, enabled, daily_time, start_date, updated_at) "
                "VALUES ('line:U-bad-enabled', 'abc', '09:00', '2026-12-21', ?)",
                (self.now.isoformat(),),
            )
        with self.assertLogs("travelbot.store", level="WARNING") as logs:
            self.assertEqual(
                self.store.get_notify_setting("line:U-bad"),
                UserNotifySettings(),
            )
            self.assertEqual(
                self.store.get_notify_setting("line:U-bad-enabled"),
                UserNotifySettings(),
            )
        self.assertTrue(any("invalid stored notify" in line for line in logs.output))
        self.assertTrue(
            any(
                "invalid stored notify enabled flag" in line
                for line in logs.output
            )
        )

    def test_claim_due_notify_users_filters_and_claims_once(self) -> None:
        day = date(2026, 12, 21)
        self.store.register_recipient("line", "U-a", self.now)
        self.store.register_recipient("telegram", "123", self.now)
        self.store.register_recipient("line", "U-disabled", self.now)
        self.store.register_recipient("line", "U-future", self.now)
        seed_notify_setting(
            self.store, "line:U-a", "09:00", day, self.now
        )
        seed_notify_setting(
            self.store, "telegram:123", "09:00", day, self.now
        )
        seed_notify_setting(
            self.store, "line:U-future", "09:00", date(2026, 12, 22), self.now
        )
        # Enabled but not registered is not eligible.
        seed_notify_setting(
            self.store, "line:U-unregistered", "09:00", day, self.now
        )
        self.assertEqual(
            self.store.claim_due_notify_users(day, "09:01", self.now), ()
        )
        self.assertEqual(
            self.store.claim_due_notify_users(day, "09:00", self.now),
            ("line:U-a", "telegram:123"),
        )
        for key in ("line:U-a", "telegram:123"):
            self.assertEqual(
                self.store.get_daily_push_state(key, day, "09:00"), "claimed"
            )
        self.assertEqual(
            self.store.claim_due_notify_users(day, "09:00", self.now), ()
        )
        # Next day is fresh again.
        self.assertEqual(
            self.store.claim_due_notify_users(
                date(2026, 12, 22), "09:00", self.now
            ),
            ("line:U-a", "telegram:123", "line:U-future"),
        )

    def test_AC1_changed_time_is_claimed_again_same_day(self) -> None:
        """AC-1/AC-2: a user already pushed today is due again at a new time."""
        day = date(2026, 12, 21)
        self.store.register_recipient("line", "U-a", self.now)
        seed_notify_setting(self.store, "line:U-a", "09:00", day, self.now)
        self.assertEqual(
            self.store.claim_due_notify_users(day, "09:00", self.now),
            ("line:U-a",),
        )
        self.assertTrue(
            self.store.update_daily_push_state(
                "line:U-a", day, "09:00", "notified", self.now
            )
        )
        # The user moves the push time to later today: due again (AC-1).
        seed_notify_setting(self.store, "line:U-a", "10:30", day, self.now)
        self.assertEqual(
            self.store.claim_due_notify_users(day, "10:30", self.now),
            ("line:U-a",),
        )
        # AC-3: the same (user, date, time) slot is never claimed twice.
        self.assertEqual(
            self.store.claim_due_notify_users(day, "10:30", self.now), ()
        )
        # Repeated changes keep producing fresh slots (AC-2).
        self.assertTrue(
            self.store.update_daily_push_state(
                "line:U-a", day, "10:30", "notified", self.now
            )
        )
        seed_notify_setting(self.store, "line:U-a", "11:45", day, self.now)
        self.assertEqual(
            self.store.claim_due_notify_users(day, "11:45", self.now),
            ("line:U-a",),
        )
        # The earlier slots' terminal states are untouched.
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", day, "09:00"),
            "notified",
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", day, "10:30"),
            "notified",
        )

    def test_claim_due_notify_users_filters_allowed_channels(self) -> None:
        day = date(2026, 12, 21)
        self.store.register_recipient("line", "U-a", self.now)
        self.store.register_recipient("telegram", "123", self.now)
        seed_notify_setting(
            self.store, "line:U-a", "09:00", day, self.now
        )
        seed_notify_setting(
            self.store, "telegram:123", "09:00", day, self.now
        )
        self.assertEqual(
            self.store.claim_due_notify_users(
                day, "09:00", self.now, allowed_channels=("line",)
            ),
            ("line:U-a",),
        )
        self.assertEqual(
            self.store.claim_due_notify_users(
                day, "09:00", self.now, allowed_channels=()
            ),
            (),
        )
        self.assertEqual(
            self.store.claim_due_notify_users(
                day, "09:00", self.now, allowed_channels=("telegram",)
            ),
            ("telegram:123",),
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-a", day, "09:00"),
            "claimed",
        )

    def test_recipient_registration_checks(self) -> None:
        self.assertFalse(self.store.is_recipient_registered("line", "U-a"))
        self.store.register_recipient("line", "U-a", self.now)
        self.assertTrue(self.store.is_recipient_registered("line", "U-a"))
        self.assertFalse(self.store.is_recipient_registered("telegram", "U-a"))

    def test_daily_state_update_and_delete_if_claimed(self) -> None:
        key = "line:U-a"
        day = date(2026, 12, 21)
        self.store.register_recipient("line", "U-a", self.now)
        seed_notify_setting(self.store, key, "09:00", day, self.now)
        self.assertEqual(
            self.store.claim_due_notify_users(day, "09:00", self.now), (key,)
        )
        self.assertTrue(
            self.store.update_daily_push_state(
                key, day, "09:00", "notified", self.now
            )
        )
        self.assertEqual(
            self.store.get_daily_push_state(key, day, "09:00"), "notified"
        )
        self.assertFalse(
            self.store.delete_daily_push_state_if_claimed(key, day, "09:00")
        )
        self.assertFalse(
            self.store.update_daily_push_state(
                "line:missing", day, "09:00", "notified", self.now
            )
        )


class WebSettingsBundleStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 25, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        self.store = NotificationStore(self.path)

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def test_AC1_bundle_saves_all_fields_and_disable_clears_notify_only(
        self,
    ) -> None:
        self.store.register_recipient("line", "U-1", self.now)
        seed_notify_setting(
            self.store, "line:U-1", "09:00", self.now.date(), self.now
        )
        self.assertEqual(
            self.store.claim_due_notify_users(
                self.now.date(), "09:00", self.now
            ),
            ("line:U-1",),
        )
        self.store.save_web_settings_bundle(
            "line:U-1",
            destination="KIX",
            date_start=date(2030, 1, 1),
            date_end=date(2030, 1, 10),
            airlines=("CI", "BR", "CI"),
            notify_enabled=True,
            notify_time="10:30",
            notify_start_date=self.now.date(),
            now=self.now,
        )
        saved = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(saved.destination, "KIX")
        self.assertEqual(saved.date_start, date(2030, 1, 1))
        self.assertEqual(saved.date_end, date(2030, 1, 10))
        self.assertEqual(saved.airlines, ("BR", "CI"))
        notify = self.store.get_notify_setting("line:U-1")
        self.assertTrue(notify.enabled)
        self.assertEqual(notify.daily_time, "10:30")
        self.assertEqual(notify.start_date, self.now.date())

        self.store.close()
        self.store = NotificationStore(self.path)
        # The first bundle's notify opt-in must survive the reopen before
        # the disable save overwrites it: this pins the cross-restart
        # persistence the removed save_notify_setting test used to cover.
        persisted = self.store.get_notify_setting("line:U-1")
        self.assertTrue(persisted.enabled)
        self.assertEqual(persisted.daily_time, "10:30")
        self.assertEqual(persisted.start_date, self.now.date())
        self.store.save_web_settings_bundle(
            "line:U-1",
            destination="NRT",
            date_start=date(2030, 2, 1),
            date_end=date(2030, 2, 5),
            airlines=("JL",),
            notify_enabled=False,
            notify_time=None,
            notify_start_date=None,
            now=self.now,
        )
        saved = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(saved.destination, "NRT")
        self.assertEqual(saved.airlines, ("JL",))
        self.assertFalse(self.store.get_notify_setting("line:U-1").enabled)
        self.assertEqual(
            self.store.get_daily_push_state(
                "line:U-1", self.now.date(), "09:00"
            ),
            "claimed",
        )

    def test_AC2_bundle_validation_rejects_before_writing(self) -> None:
        for kwargs in (
            {"destination": "xx"},
            {
                "date_start": date(2030, 2, 1),
                "date_end": date(2030, 1, 1),
            },
            {"airlines": ()},
            {"notify_enabled": True, "notify_time": "9:00"},
        ):
            with self.subTest(kwargs=kwargs):
                args = {
                    "destination": "KIX",
                    "date_start": date(2030, 1, 1),
                    "date_end": date(2030, 1, 5),
                    "airlines": ("BR", "CI"),
                    "notify_enabled": True,
                    "notify_time": "10:30",
                    "notify_start_date": self.now.date(),
                    "now": self.now,
                }
                args.update(kwargs)
                with self.assertRaises(ValueError):
                    self.store.save_web_settings_bundle("line:U-1", **args)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
                self.assertFalse(
                    self.store.get_notify_setting("line:U-1").enabled
                )

    def test_AC1_bundle_rolls_back_every_table_on_mid_transaction_error(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR",),
            ),
            self.now,
        )
        seed_notify_setting(
            self.store, "line:U-1", "09:00", self.now.date(), self.now
        )
        self.store._connection.execute(
            """
            CREATE TRIGGER fail_notify_update
            BEFORE UPDATE ON user_notify_settings
            BEGIN
                SELECT RAISE(ABORT, 'forced failure');
            END;
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save_web_settings_bundle(
                "line:U-1",
                destination="KIX",
                date_start=date(2030, 1, 1),
                date_end=date(2030, 1, 10),
                airlines=("CI", "JL"),
                notify_enabled=True,
                notify_time="10:30",
                notify_start_date=self.now.date(),
                now=self.now,
            )
        saved = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(saved.destination, "FUK")
        self.assertEqual(saved.date_start, date(2027, 2, 8))
        self.assertEqual(saved.date_end, date(2027, 2, 15))
        self.assertEqual(saved.airlines, ("BR",))
        notify = self.store.get_notify_setting("line:U-1")
        self.assertEqual(notify.daily_time, "09:00")

    def test_bundle_none_airlines_clears_personal_restriction(self) -> None:
        now = self.now
        self.store.save_web_settings_bundle(
            "line:U-1",
            destination="KIX",
            date_start=date(2030, 1, 1),
            date_end=date(2030, 1, 10),
            airlines=("BR", "CI"),
            notify_enabled=False,
            notify_time=None,
            notify_start_date=None,
            now=now,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            ("BR", "CI"),
        )
        self.store.save_web_settings_bundle(
            "line:U-1",
            destination="NRT",
            date_start=date(2030, 2, 1),
            date_end=date(2030, 2, 5),
            airlines=None,
            notify_enabled=False,
            notify_time=None,
            notify_start_date=None,
            now=now,
        )
        saved = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(saved.destination, "NRT")
        self.assertIsNone(saved.airlines)
        rows = self.store._connection.execute(
            "SELECT COUNT(*) FROM user_airline_settings WHERE user_id = ?",
            ("line:U-1",),
        ).fetchone()[0]
        self.assertEqual(rows, 0)

    def test_bundle_rollback_keeps_old_restriction_when_clearing_fails(
        self,
    ) -> None:
        now = self.now
        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BR",),
            ),
            now,
        )
        seed_notify_setting(
            self.store, "line:U-1", "09:00", now.date(), now
        )
        self.store._connection.execute(
            """
            CREATE TRIGGER fail_notify_insert
            BEFORE INSERT ON user_notify_settings
            BEGIN
                SELECT RAISE(ABORT, 'forced failure');
            END;
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save_web_settings_bundle(
                "line:U-1",
                destination="KIX",
                date_start=date(2030, 1, 1),
                date_end=date(2030, 1, 10),
                airlines=None,
                notify_enabled=True,
                notify_time="10:30",
                notify_start_date=now.date(),
                now=now,
            )
        saved = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(saved.destination, "FUK")
        self.assertEqual(saved.airlines, ("BR",))


class AirlineResetMigrationTests(unittest.TestCase):
    KEY = "legacy_airline_allowlist_cleared_v1"

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 26, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_AC8_first_open_clears_legacy_airline_rows_only_once(self) -> None:
        now = self.now
        store = NotificationStore(self.path)
        try:
            store.register_recipient("line", "U-a", now)
            store.register_recipient("telegram", "999", now)
            store.import_legacy_recipients_once((), (), now)
            store.save_user_search_settings(
                "line:U-a",
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=("BR", "CI"),
                ),
                now,
            )
            store.save_user_search_settings(
                "telegram:999",
                UserSearchSettings(destination="NRT", airlines=("JL",)),
                now,
            )
            seed_notify_setting(store, "line:U-a", "10:30", now.date(), now)
            store.claim_due_notify_users(now.date(), "10:30", now)
            store.update_daily_push_state(
                "line:U-a", now.date(), "10:30", "notified", now
            )
            store.claim_search(
                now, user_key="line:U-a", max_queries=10, window_minutes=60
            )
            store.claim_webhook_event("evt-1", now)
            store.save_telegram_offset(42, now)
            store.create_web_long_token(
                "long-hash", "line:U-a", now + timedelta(days=1), now
            )
            with store._lock:
                store._connection.execute(
                    "DELETE FROM app_metadata WHERE key = ?", (self.KEY,)
                )
        finally:
            store.close()

        with self.assertNoLogs("travelbot.store", level="WARNING"):
            reopened = NotificationStore(self.path)
        try:
            self.assertEqual(
                int(
                    reopened._connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0]
                ),
                3,
            )
            row = reopened._connection.execute(
                "SELECT value FROM app_metadata WHERE key = ?", (self.KEY,)
            ).fetchone()
            self.assertEqual(row[0], "1")
            self.assertEqual(
                reopened.get_user_search_settings("line:U-a"),
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                ),
            )
            self.assertEqual(
                reopened.get_user_search_settings("telegram:999"),
                UserSearchSettings(destination="NRT"),
            )
            self.assertEqual(
                reopened._connection.execute(
                    "SELECT COUNT(*) FROM user_airline_settings"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                reopened.list_recipients(),
                (("line", "U-a"), ("telegram", "999")),
            )
            notify = reopened.get_notify_setting("line:U-a")
            self.assertTrue(notify.enabled)
            self.assertEqual(notify.daily_time, "10:30")
            self.assertEqual(
                reopened.get_daily_push_state(
                    "line:U-a", now.date(), "10:30"
                ),
                "notified",
            )
            self.assertEqual(
                reopened.recent_search_count(
                    now, 60, user_key="line:U-a"
                ),
                1,
            )
            self.assertFalse(reopened.claim_webhook_event("evt-1", now))
            self.assertEqual(reopened.get_telegram_offset(), 42)
            self.assertEqual(
                reopened.get_web_long_token_user("long-hash", now),
                "line:U-a",
            )
            row = reopened._connection.execute(
                "SELECT value FROM app_metadata WHERE key = ?",
                ("legacy_allowlist_imported",),
            ).fetchone()
            self.assertIsNotNone(row)

            reopened.save_user_search_settings(
                "line:U-a",
                UserSearchSettings(
                    destination="KIX",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=("JL", "BR"),
                ),
                now,
            )
        finally:
            reopened.close()

        reopened_again = NotificationStore(self.path)
        try:
            saved = reopened_again.get_user_search_settings("line:U-a")
            self.assertEqual(saved.airlines, ("BR", "JL"))
            self.assertEqual(
                reopened_again._connection.execute(
                    "SELECT COUNT(*) FROM user_airline_settings"
                ).fetchone()[0],
                1,
            )
        finally:
            reopened_again.close()

    def test_AC8_fresh_database_records_marker(self) -> None:
        store = NotificationStore(self.path)
        try:
            row = store._connection.execute(
                "SELECT value FROM app_metadata WHERE key = ?", (self.KEY,)
            ).fetchone()
            self.assertEqual(row[0], "1")
            self.assertEqual(
                store._connection.execute(
                    "SELECT COUNT(*) FROM user_airline_settings"
                ).fetchone()[0],
                0,
            )
        finally:
            store.close()


class MaxStopsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_AC4_AC5_old_v3_schema_adds_max_stops_without_data_loss(self) -> None:
        connection = sqlite3.connect(self.path)
        with connection:
            connection.executescript(
                """
                CREATE TABLE user_search_settings (
                    user_id TEXT PRIMARY KEY,
                    destination TEXT,
                    date_start TEXT,
                    date_end TEXT,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO user_search_settings(
                    user_id, destination, date_start, date_end, updated_at
                ) VALUES (
                    'line:U-old', 'KIX', '2027-02-08', '2027-02-15',
                    '2026-12-14T09:00:00+08:00'
                );
                PRAGMA user_version = 3;
                """
            )
        connection.close()

        store = NotificationStore(self.path)
        try:
            columns = {
                row[1]
                for row in store._connection.execute(
                    "PRAGMA table_info(user_search_settings)"
                )
            }
            self.assertIn("max_stops", columns)
            self.assertEqual(
                store._connection.execute(
                    "PRAGMA user_version"
                ).fetchone()[0],
                3,
            )
            old = store.get_user_search_settings("line:U-old")
            self.assertEqual(old.destination, "KIX")
            self.assertEqual(old.date_start, date(2027, 2, 8))
            self.assertEqual(old.date_end, date(2027, 2, 15))
            self.assertIsNone(old.max_stops)
        finally:
            store.close()

        reopened = NotificationStore(self.path)
        try:
            self.assertIsNone(
                reopened.get_user_search_settings("line:U-old").max_stops
            )
            for value in (None, 0, 1, 2):
                reopened.save_user_search_settings(
                    "line:U-old",
                    UserSearchSettings(
                        destination="KIX",
                        date_start=date(2027, 2, 8),
                        date_end=date(2027, 2, 15),
                        max_stops=value,
                    ),
                    self.now,
                )
                self.assertEqual(
                    reopened.get_user_search_settings("line:U-old").max_stops,
                    value,
                )
            with self.assertRaises(ValueError):
                reopened.save_user_search_settings(
                    "line:U-old",
                    UserSearchSettings(max_stops=3),  # type: ignore[arg-type]
                    self.now,
                )
            self.assertEqual(
                reopened.get_user_search_settings("line:U-old").max_stops, 2
            )
        finally:
            reopened.close()

    def test_AC5_stored_invalid_max_stops_is_ignored(self) -> None:
        store = NotificationStore(self.path)
        try:
            store.save_user_search_settings(
                "line:U-bad",
                UserSearchSettings(destination="KIX", max_stops=1),
                self.now,
            )
            store._connection.execute(
                "UPDATE user_search_settings SET max_stops = 7 WHERE user_id = ?",
                ("line:U-bad",),
            )
            self.assertIsNone(
                store.get_user_search_settings("line:U-bad").max_stops
            )
        finally:
            store.close()

    def test_AC5_web_bundle_saves_max_stops_atomically(self) -> None:
        store = NotificationStore(self.path)
        try:
            store.save_web_settings_bundle(
                "line:U-web",
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=None,
                notify_enabled=False,
                notify_time=None,
                notify_start_date=None,
                now=self.now,
                max_stops=1,
            )
            saved = store.get_user_search_settings("line:U-web")
            self.assertEqual(saved.max_stops, 1)
            with self.assertRaises(ValueError):
                store.save_web_settings_bundle(
                    "line:U-web",
                    destination="NRT",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=None,
                    notify_enabled=False,
                    notify_time=None,
                    notify_start_date=None,
                    now=self.now,
                    max_stops=3,  # type: ignore[arg-type]
                )
            saved = store.get_user_search_settings("line:U-web")
            self.assertEqual(saved.destination, "KIX")
            self.assertEqual(saved.max_stops, 1)
        finally:
            store.close()


class PushSettingsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.now = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_AC2_AC5_legacy_v3_gets_push_table_and_defaults_to_five(self) -> None:
        connection = sqlite3.connect(self.path)
        with connection:
            connection.executescript(
                """
                CREATE TABLE user_notify_settings (
                    user_id TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    daily_time TEXT,
                    start_date TEXT,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO user_notify_settings(
                    user_id, enabled, daily_time, start_date, updated_at
                ) VALUES (
                    'line:U-old', 1, '10:30', '2026-12-21',
                    '2026-12-14T09:00:00+08:00'
                );
                PRAGMA user_version = 3;
                """
            )
        connection.close()
        store = NotificationStore(self.path)
        try:
            tables = {
                row[0]
                for row in store._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("user_push_settings", tables)
            self.assertEqual(
                store._connection.execute(
                    "PRAGMA user_version"
                ).fetchone()[0],
                3,
            )
            setting = store.get_notify_setting("line:U-old")
            self.assertTrue(setting.enabled)
            self.assertEqual(setting.daily_time, "10:30")
            self.assertEqual(setting.result_limit, 5)
        finally:
            store.close()
        reopened = NotificationStore(self.path)
        try:
            self.assertEqual(
                reopened.get_notify_setting("line:U-old").result_limit, 5
            )
        finally:
            reopened.close()

    def test_AC5_bundle_preserves_result_limit_when_disabled_and_validates(
        self,
    ) -> None:
        store = NotificationStore(self.path)
        try:
            store.save_web_settings_bundle(
                "line:U-push",
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=None,
                notify_enabled=True,
                notify_time="10:30",
                notify_start_date=date(2026, 12, 21),
                now=self.now,
                result_limit=25,
            )
            self.assertEqual(
                store.get_notify_setting("line:U-push").result_limit, 25
            )
            store.save_web_settings_bundle(
                "line:U-push",
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=None,
                notify_enabled=False,
                notify_time=None,
                notify_start_date=None,
                now=self.now,
                result_limit=25,
            )
            disabled = store.get_notify_setting("line:U-push")
            self.assertFalse(disabled.enabled)
            self.assertEqual(disabled.result_limit, 25)
            store.save_web_settings_bundle(
                "line:U-push",
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=None,
                notify_enabled=True,
                notify_time="10:30",
                notify_start_date=date(2026, 12, 21),
                now=self.now,
                result_limit=10,
            )
            self.assertEqual(
                store.get_notify_setting("line:U-push").result_limit, 10
            )
            with self.assertRaises(ValueError):
                store.save_web_settings_bundle(
                    "line:U-push",
                    destination="NRT",
                    date_start=date(2027, 2, 8),
                    date_end=date(2027, 2, 15),
                    airlines=None,
                    notify_enabled=False,
                    notify_time=None,
                    notify_start_date=None,
                    now=self.now,
                    result_limit=7,
                )
            saved = store.get_user_search_settings("line:U-push")
            self.assertEqual(saved.destination, "KIX")
            self.assertEqual(
                store.get_notify_setting("line:U-push").result_limit, 10
            )
        finally:
            store.close()
        reopened = NotificationStore(self.path)
        try:
            self.assertEqual(
                reopened.get_notify_setting("line:U-push").result_limit, 10
            )
        finally:
            reopened.close()

    def test_AC2_AC5_invalid_stored_result_limit_falls_back_to_five_with_warning(
        self,
    ) -> None:
        store = NotificationStore(self.path)
        try:
            store.save_web_settings_bundle(
                "line:U-bad",
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=None,
                notify_enabled=True,
                notify_time="10:30",
                notify_start_date=date(2026, 12, 21),
                now=self.now,
                result_limit=20,
            )
            store._connection.execute(
                "UPDATE user_push_settings SET result_limit = 7 WHERE user_id = ?",
                ("line:U-bad",),
            )
            with self.assertLogs("travelbot.store", level="WARNING") as logs:
                setting = store.get_notify_setting("line:U-bad")
            self.assertTrue(setting.enabled)
            self.assertEqual(setting.result_limit, 5)
            self.assertTrue(
                any("result_limit" in line for line in logs.output)
            )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
