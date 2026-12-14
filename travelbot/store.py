from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path

from .config import MAX_TRIP_DAYS, MIN_TRIP_DAYS

logger = logging.getLogger(__name__)

# This app does not migrate old databases. Bumping the schema version drops
# the known tables and recreates them; schedule/manual-query/webhook history is
# intentionally disposable here.
_SCHEMA_VERSION = 2
_KNOWN_TABLES = (
    "schedule_runs",
    "notified_offers",
    "webhook_events",
    "source_budget_daily",
    "schedule_route_runs",
    "user_trip_days",
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_runs (
    local_date TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_budget_daily (
    local_date TEXT PRIMARY KEY,
    manual_queries INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_trip_days (
    user_id TEXT PRIMARY KEY,
    trip_days INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# `manual_queries` is a historical column name. It now stores the shared
# number of searches that actually reached the provider today (scheduled and
# manual), because the daily limit is shared by every allowlisted user.


class NotificationStore:
    """SQLite store for schedule idempotency, webhook dedup, and search quota."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._reset_if_needed()
            self._connection.executescript(_SCHEMA)
            self._connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _reset_if_needed(self) -> None:
        version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
        if version == _SCHEMA_VERSION:
            return
        existing = self._table_names()
        if existing:
            logger.warning(
                "Resetting database schema at %s (user_version=%s); dropping "
                "tables: %s.",
                self.path,
                version,
                ", ".join(sorted(existing)),
            )
        for table in _KNOWN_TABLES:
            self._connection.execute(f"DROP TABLE IF EXISTS {table}")

    def _table_names(self) -> set[str]:
        return {
            str(row[0])
            for row in self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }

    def claim_schedule_run(self, local_date: date, now: datetime) -> bool:
        """Claim at most one scheduled attempt per local calendar day.

        A run interrupted by shutdown is recorded as ``interrupted`` and may
        be reclaimed on the next start; a completed/errored run is not.
        """
        with self._lock:
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO schedule_runs(local_date, status, updated_at)
                VALUES (?, 'running', ?)
                """,
                (local_date.isoformat(), now.isoformat()),
            )
            if cursor.rowcount == 1:
                return True
            cursor = self._connection.execute(
                """
                UPDATE schedule_runs
                SET status = 'running', updated_at = ?
                WHERE local_date = ? AND status = 'interrupted'
                """,
                (now.isoformat(), local_date.isoformat()),
            )
            return cursor.rowcount == 1

    def finish_schedule_run(self, local_date: date, status: str, now: datetime) -> None:
        with self._lock:
            self._connection.execute(
                """
                UPDATE schedule_runs
                SET status = ?, updated_at = ?
                WHERE local_date = ?
                """,
                (status, now.isoformat(), local_date.isoformat()),
            )

    def schedule_status(self, local_date: date) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT status FROM schedule_runs WHERE local_date = ?",
                (local_date.isoformat(),),
            ).fetchone()
            return None if row is None else str(row["status"])

    def claim_search(
        self, local_date: date, now: datetime, *, daily_limit: int = 10
    ) -> bool:
        """Atomically count one shared provider search for the local day.

        Cache hits and unconfigured sources never call this method. The
        counter is shared by scheduled and manual searches and survives
        restarts.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_budget_row(local_date, now)
                row = self._connection.execute(
                    "SELECT manual_queries FROM source_budget_daily WHERE local_date = ?",
                    (local_date.isoformat(),),
                ).fetchone()
                if int(row["manual_queries"]) >= daily_limit:
                    self._connection.execute("ROLLBACK")
                    return False
                self._connection.execute(
                    """
                    UPDATE source_budget_daily
                    SET manual_queries = manual_queries + 1, updated_at = ?
                    WHERE local_date = ?
                    """,
                    (now.isoformat(), local_date.isoformat()),
                )
                self._connection.execute("COMMIT")
                return True
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def search_count(self, local_date: date) -> int:
        """Number of shared provider searches already counted for the day."""
        with self._lock:
            row = self._connection.execute(
                "SELECT manual_queries FROM source_budget_daily WHERE local_date = ?",
                (local_date.isoformat(),),
            ).fetchone()
            return 0 if row is None else int(row["manual_queries"])

    def _ensure_budget_row(self, local_date: date, now: datetime) -> None:
        self._connection.execute(
            """
            INSERT OR IGNORE INTO source_budget_daily(
                local_date, manual_queries, updated_at
            ) VALUES (?, 0, ?)
            """,
            (local_date.isoformat(), now.isoformat()),
        )

    def get_user_trip_days(self, user_id: str) -> int | None:
        """Return a user's stored trip_days, ignoring invalid rows."""
        with self._lock:
            row = self._connection.execute(
                "SELECT trip_days FROM user_trip_days WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        raw_value = row["trip_days"]
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            value = None
        if value is None or value < MIN_TRIP_DAYS or value > MAX_TRIP_DAYS:
            logger.warning(
                "Ignoring invalid stored trip_days for %s: %r",
                user_id[:3] + "..." if len(user_id) > 6 else "***",
                raw_value,
            )
            return None
        return value

    def set_user_trip_days(
        self, user_id: str, trip_days: int, now: datetime
    ) -> None:
        if (
            isinstance(trip_days, bool)
            or not isinstance(trip_days, int)
            or trip_days < MIN_TRIP_DAYS
            or trip_days > MAX_TRIP_DAYS
        ):
            raise ValueError(
                f"trip_days must be an integer between {MIN_TRIP_DAYS} and {MAX_TRIP_DAYS}."
            )
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO user_trip_days(user_id, trip_days, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    trip_days = excluded.trip_days,
                    updated_at = excluded.updated_at
                """,
                (user_id, trip_days, now.isoformat()),
            )

    def clear_user_trip_days(self, user_id: str) -> None:
        with self._lock:
            self._connection.execute(
                "DELETE FROM user_trip_days WHERE user_id = ?",
                (user_id,),
            )

    def claim_webhook_event(self, event_id: str, now: datetime) -> bool:
        with self._lock:
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO webhook_events(event_id, seen_at) VALUES (?, ?)",
                (event_id, now.isoformat()),
            )
            return cursor.rowcount == 1

    def close(self) -> None:
        with self._lock:
            self._connection.close()
