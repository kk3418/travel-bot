from __future__ import annotations

import logging
import re
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path

from .config import MAX_DATE_RANGE_DAYS, MAX_TRIP_DAYS, MIN_TRIP_DAYS
from .models import UserSearchSettings

logger = logging.getLogger(__name__)

# Bumping the schema version drops the known tables and recreates them; the
# schema version stays at 2 for additive tables (e.g. user_search_settings)
# so existing quotas, schedule claims, and valid legacy trip_days survive.
_SCHEMA_VERSION = 2
_KNOWN_TABLES = (
    "schedule_runs",
    "notified_offers",
    "webhook_events",
    "source_budget_daily",
    "schedule_route_runs",
    "user_trip_days",
    "user_search_settings",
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
CREATE TABLE IF NOT EXISTS user_search_settings (
    user_id TEXT PRIMARY KEY,
    destination TEXT,
    trip_days INTEGER,
    date_start TEXT,
    date_end TEXT,
    updated_at TEXT NOT NULL
);
"""
_AIRPORT_PATTERN = re.compile(r"^[A-Z]{3}$")
_DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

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
            self._migrate_legacy_trip_days()
            self._connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _migrate_legacy_trip_days(self) -> None:
        """Copy valid legacy per-user trip_days into the new settings table.

        The old table is kept for compatibility, but values outside the new
        2..14 range are ignored (with a warning) rather than carried forward.
        """
        rows = self._connection.execute(
            "SELECT user_id, trip_days, updated_at FROM user_trip_days"
        ).fetchall()
        for row in rows:
            raw_value = row["trip_days"]
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                value = None
            if (
                value is None
                or isinstance(raw_value, bool)
                or value < MIN_TRIP_DAYS
                or value > MAX_TRIP_DAYS
                or raw_value != value
            ):
                logger.warning(
                    "Ignoring invalid legacy trip_days for %s: %r",
                    _mask_user_id(str(row["user_id"])),
                    raw_value,
                )
                continue
            self._connection.execute(
                """
                INSERT OR IGNORE INTO user_search_settings(
                    user_id, trip_days, updated_at
                ) VALUES (?, ?, ?)
                """,
                (row["user_id"], value, row["updated_at"]),
            )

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

    def get_user_search_settings(self, user_id: str) -> UserSearchSettings:
        """Return validated per-user overrides; invalid stored fields are unset."""
        with self._lock:
            row = self._connection.execute(
                """
                SELECT destination, trip_days, date_start, date_end
                FROM user_search_settings WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None:
            return UserSearchSettings()

        destination = row["destination"]
        if destination is not None:
            if not isinstance(destination, str) or not _AIRPORT_PATTERN.fullmatch(
                destination
            ):
                logger.warning(
                    "Ignoring invalid stored destination for %s: %r",
                    _mask_user_id(user_id),
                    destination,
                )
                destination = None

        raw_trip_days = row["trip_days"]
        trip_days: int | None = None
        if raw_trip_days is not None:
            try:
                parsed_days = int(raw_trip_days)
            except (TypeError, ValueError):
                parsed_days = None
            if (
                parsed_days is None
                or raw_trip_days != parsed_days
                or parsed_days < MIN_TRIP_DAYS
                or parsed_days > MAX_TRIP_DAYS
            ):
                logger.warning(
                    "Ignoring invalid stored trip_days for %s: %r",
                    _mask_user_id(user_id),
                    raw_trip_days,
                )
            else:
                trip_days = parsed_days

        date_start, date_end = _parse_stored_date_range(
            user_id, row["date_start"], row["date_end"]
        )
        return UserSearchSettings(
            destination=destination,
            trip_days=trip_days,
            date_start=date_start,
            date_end=date_end,
        )

    def save_user_search_settings(
        self, user_id: str, settings: UserSearchSettings, now: datetime
    ) -> None:
        destination = settings.destination
        if destination is not None and (
            not isinstance(destination, str)
            or not _AIRPORT_PATTERN.fullmatch(destination)
        ):
            raise ValueError("destination must be a 3-letter uppercase IATA code.")
        trip_days = settings.trip_days
        if trip_days is not None and (
            isinstance(trip_days, bool)
            or not isinstance(trip_days, int)
            or trip_days < MIN_TRIP_DAYS
            or trip_days > MAX_TRIP_DAYS
        ):
            raise ValueError(
                f"trip_days must be an integer between {MIN_TRIP_DAYS} and {MAX_TRIP_DAYS}."
            )
        date_start, date_end = settings.date_start, settings.date_end
        if (date_start is None) != (date_end is None):
            raise ValueError("date_start and date_end must be set together.")
        if date_start is not None and date_end is not None:
            if date_start > date_end:
                raise ValueError("date_start must not be after date_end.")
            if (date_end - date_start).days + 1 > MAX_DATE_RANGE_DAYS:
                raise ValueError(
                    f"date range must be at most {MAX_DATE_RANGE_DAYS} days (inclusive)."
                )
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO user_search_settings(
                    user_id, destination, trip_days, date_start, date_end, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    destination = excluded.destination,
                    trip_days = excluded.trip_days,
                    date_start = excluded.date_start,
                    date_end = excluded.date_end,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    destination,
                    trip_days,
                    date_start.isoformat() if date_start is not None else None,
                    date_end.isoformat() if date_end is not None else None,
                    now.isoformat(),
                ),
            )

    def clear_user_search_settings(self, user_id: str) -> None:
        with self._lock:
            self._connection.execute(
                "DELETE FROM user_search_settings WHERE user_id = ?",
                (user_id,),
            )
            self._connection.execute(
                "DELETE FROM user_trip_days WHERE user_id = ?",
                (user_id,),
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


def _parse_stored_date_range(
    user_id: str, raw_start: object, raw_end: object
) -> tuple[date | None, date | None]:
    if raw_start is None and raw_end is None:
        return None, None
    if (
        not isinstance(raw_start, str)
        or not isinstance(raw_end, str)
        or not _DATE_PATTERN.fullmatch(raw_start)
        or not _DATE_PATTERN.fullmatch(raw_end)
    ):
        logger.warning(
            "Ignoring invalid stored date range for %s: %r..%r",
            _mask_user_id(user_id),
            raw_start,
            raw_end,
        )
        return None, None
    try:
        start = date.fromisoformat(raw_start)
        end = date.fromisoformat(raw_end)
    except ValueError:
        logger.warning(
            "Ignoring invalid stored date range for %s: %r..%r",
            _mask_user_id(user_id),
            raw_start,
            raw_end,
        )
        return None, None
    if start > end or (end - start).days + 1 > MAX_DATE_RANGE_DAYS:
        logger.warning(
            "Ignoring invalid stored date range for %s: %r..%r",
            _mask_user_id(user_id),
            raw_start,
            raw_end,
        )
        return None, None
    return start, end


def _mask_user_id(user_id: str) -> str:
    if len(user_id) <= 6:
        return "***"
    return f"{user_id[:3]}...{user_id[-3:]}"
