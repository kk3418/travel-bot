from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Literal

from .models import UserNotifySettings, UserSearchSettings

logger = logging.getLogger(__name__)

SearchClaimResult = Literal["claimed", "quota_exhausted", "rate_limited"]

# Bumping the schema version drops the known tables and recreates them. v3
# changed per-user keys from bare LINE userIds to channel-qualified
# "channel:user_id" strings; the stored settings are reconstructable, so the
# tables are dropped rather than migrated. v3 stays in place for additive
# tables (recipient registry, rate-limit events, metadata) so existing v3
# databases keep their user settings and budgets.
_SCHEMA_VERSION = 3
# Some names below (schedule_runs, notified_offers, schedule_route_runs,
# user_trip_days) are #26/#27 leftovers that fresh databases no longer
# create; they stay listed so a future version bump still drops them from
# legacy databases.
_KNOWN_TABLES = (
    "schedule_runs",
    "notified_offers",
    "webhook_events",
    "source_budget_daily",
    "schedule_route_runs",
    "user_trip_days",
    "user_search_settings",
    "telegram_poll_state",
    "registered_recipients",
    "search_events",
    "app_metadata",
    "user_airline_settings",
    "user_notify_settings",
    "user_daily_push_state",
    "line_web_short_tokens",
    "line_web_long_tokens",
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_budget_daily (
    local_date TEXT PRIMARY KEY,
    manual_queries INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_search_settings (
    user_id TEXT PRIMARY KEY,
    destination TEXT,
    date_start TEXT,
    date_end TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_poll_state (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS registered_recipients (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    user_id TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE(channel, user_id)
);
CREATE TABLE IF NOT EXISTS search_events (
    id INTEGER PRIMARY KEY,
    occurred_at_us INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_search_events_occurred_at
    ON search_events(occurred_at_us);
CREATE TABLE IF NOT EXISTS app_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_airline_settings (
    user_id TEXT PRIMARY KEY,
    airlines TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_notify_settings (
    user_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    daily_time TEXT,
    start_date TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_daily_push_state (
    user_id TEXT NOT NULL,
    local_date TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, local_date)
);
CREATE TABLE IF NOT EXISTS line_web_short_tokens (
    token_hash TEXT PRIMARY KEY,
    user_key TEXT NOT NULL,
    expires_at_us INTEGER NOT NULL,
    used_at_us INTEGER,
    created_at_us INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_line_web_short_tokens_expires
    ON line_web_short_tokens(expires_at_us);
CREATE TABLE IF NOT EXISTS line_web_long_tokens (
    token_hash TEXT PRIMARY KEY,
    user_key TEXT NOT NULL,
    expires_at_us INTEGER NOT NULL,
    created_at_us INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_line_web_long_tokens_expires
    ON line_web_long_tokens(expires_at_us);
"""
_AIRPORT_PATTERN = re.compile(r"^[A-Z]{3}$")
_AIRLINE_PATTERN = re.compile(r"^[A-Z0-9]{2}$")
_DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# Shared HH:MM validation (24-hour, strict two-digit) used by command
# parsing, service-level checks and store persistence.
NOTIFY_TIME_PATTERN = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_TELEGRAM_OFFSET_KEY = "offset"
_LEGACY_IMPORT_KEY = "legacy_allowlist_imported"
_LEGACY_AIRLINE_RESET_KEY = "legacy_airline_allowlist_cleared_v1"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# `manual_queries` is a historical column name. It now stores the shared
# number of searches that actually reached the provider today (scheduled and
# manual), because the daily limit is shared by every registered user.


class NotificationStore:
    """SQLite store for webhook dedup, search quota, and per-user settings."""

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
            self._clear_legacy_airline_settings_once()

    def _clear_legacy_airline_settings_once(self) -> None:
        """Clear pre-upgrade personal airline lists once (idempotent).

        Searches now default to all airlines; existing per-user allowlists
        were created under the old config-default model and are cleared on
        the first open by the new code. The marker in app_metadata keeps
        later user-chosen restrictions intact across restarts.
        """
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            existing = self._connection.execute(
                "SELECT value FROM app_metadata WHERE key = ?",
                (_LEGACY_AIRLINE_RESET_KEY,),
            ).fetchone()
            if existing is not None:
                self._connection.execute("ROLLBACK")
                return
            cursor = self._connection.execute(
                "DELETE FROM user_airline_settings"
            )
            if cursor.rowcount:
                logger.info(
                    "Cleared %s legacy personal airline restriction row(s).",
                    cursor.rowcount,
                )
            self._connection.execute(
                "INSERT INTO app_metadata(key, value) VALUES (?, ?)",
                (_LEGACY_AIRLINE_RESET_KEY, "1"),
            )
            self._connection.execute("COMMIT")
        except Exception:
            self._connection.execute("ROLLBACK")
            raise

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

    def claim_search(
        self,
        local_date: date,
        now: datetime,
        *,
        daily_limit: int = 10,
        max_queries: int | None = None,
        window_minutes: int = 60,
    ) -> SearchClaimResult:
        """Atomically count one shared provider search for the local day.

        Cache hits and unconfigured sources never call this method. The
        daily counter is shared by scheduled and manual searches and survives
        restarts. When ``max_queries`` is provided, the claim is also checked
        against the global sliding window; daily quota exhaustion takes
        precedence over the short-window limit.
        """
        now_us = _to_epoch_us(now)
        cutoff_us = now_us - window_minutes * 60 * 1_000_000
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
                    return "quota_exhausted"
                if max_queries is not None:
                    recent = self._connection.execute(
                        """
                        SELECT COUNT(*) FROM search_events
                        WHERE occurred_at_us > ?
                        """,
                        (cutoff_us,),
                    ).fetchone()[0]
                    if int(recent) >= max_queries:
                        self._connection.execute("ROLLBACK")
                        return "rate_limited"
                self._connection.execute(
                    """
                    UPDATE source_budget_daily
                    SET manual_queries = manual_queries + 1, updated_at = ?
                    WHERE local_date = ?
                    """,
                    (now.isoformat(), local_date.isoformat()),
                )
                self._connection.execute(
                    "DELETE FROM search_events WHERE occurred_at_us <= ?",
                    (cutoff_us,),
                )
                self._connection.execute(
                    "INSERT INTO search_events(occurred_at_us) VALUES (?)",
                    (now_us,),
                )
                self._connection.execute("COMMIT")
                return "claimed"
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def recent_search_count(
        self, now: datetime, window_minutes: int
    ) -> int:
        """Provider searches still inside the sliding window at ``now``."""
        cutoff_us = (
            _to_epoch_us(now) - window_minutes * 60 * 1_000_000
        )
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) FROM search_events WHERE occurred_at_us > ?",
                (cutoff_us,),
            ).fetchone()
            return int(row[0])

    def register_recipient(
        self, channel: str, user_id: str, now: datetime
    ) -> None:
        """Register a user for daily pushes; duplicate registrations keep order."""
        if not channel or not user_id:
            return
        with self._lock:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO registered_recipients(
                    channel, user_id, registered_at
                ) VALUES (?, ?, ?)
                """,
                (channel, user_id, now.isoformat()),
            )

    def unregister_recipient(self, channel: str, user_id: str) -> None:
        """Remove a user from the daily-push registry (personal settings remain)."""
        with self._lock:
            self._connection.execute(
                "DELETE FROM registered_recipients WHERE channel = ? AND user_id = ?",
                (channel, user_id),
            )

    def list_recipients(self) -> tuple[tuple[str, str], ...]:
        """Registered (channel, user_id) pairs in first-registration order."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT channel, user_id FROM registered_recipients ORDER BY id"
            ).fetchall()
        return tuple((str(row[0]), str(row[1])) for row in rows)

    def import_legacy_recipients_once(
        self,
        line_user_ids: Iterable[str],
        telegram_chat_ids: Iterable[str],
        now: datetime,
    ) -> bool:
        """Import legacy allowlist env recipients once, on first startup.

        The flag is written even when both lists are empty so later env
        changes never trigger an import. Returns True when this call ran the
        one-time import and False when it had already happened.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._connection.execute(
                    "SELECT value FROM app_metadata WHERE key = ?",
                    (_LEGACY_IMPORT_KEY,),
                ).fetchone()
                if existing is not None:
                    self._connection.execute("ROLLBACK")
                    return False
                for user_id in line_user_ids:
                    if not user_id:
                        continue
                    self._connection.execute(
                        """
                        INSERT OR IGNORE INTO registered_recipients(
                            channel, user_id, registered_at
                        ) VALUES ('line', ?, ?)
                        """,
                        (user_id, now.isoformat()),
                    )
                for chat_id in telegram_chat_ids:
                    if not chat_id:
                        continue
                    self._connection.execute(
                        """
                        INSERT OR IGNORE INTO registered_recipients(
                            channel, user_id, registered_at
                        ) VALUES ('telegram', ?, ?)
                        """,
                        (chat_id, now.isoformat()),
                    )
                self._connection.execute(
                    "INSERT INTO app_metadata(key, value) VALUES (?, ?)",
                    (_LEGACY_IMPORT_KEY, "1"),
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
                SELECT destination, date_start, date_end
                FROM user_search_settings WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            airlines_row = self._connection.execute(
                "SELECT airlines FROM user_airline_settings WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None and airlines_row is None:
            return UserSearchSettings()

        destination = row["destination"] if row is not None else None
        if destination is not None:
            if not isinstance(destination, str) or not _AIRPORT_PATTERN.fullmatch(
                destination
            ):
                logger.warning(
                    "Ignoring invalid stored destination for %s: %r",
                    mask_user_id(user_id),
                    destination,
                )
                destination = None

        if row is None:
            date_start, date_end = None, None
        else:
            date_start, date_end = _parse_stored_date_range(
                user_id, row["date_start"], row["date_end"]
            )
        airlines = (
            None
            if airlines_row is None
            else _parse_stored_airlines(user_id, airlines_row["airlines"])
        )
        return UserSearchSettings(
            destination=destination,
            date_start=date_start,
            date_end=date_end,
            airlines=airlines,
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
        date_start, date_end = settings.date_start, settings.date_end
        if (date_start is None) != (date_end is None):
            raise ValueError("date_start and date_end must be set together.")
        if date_start is not None and date_end is not None:
            if date_start > date_end:
                raise ValueError("date_start must not be after date_end.")
        airlines = _normalize_stored_airlines(settings.airlines)
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    """
                    INSERT INTO user_search_settings(
                        user_id, destination, date_start, date_end, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        destination = excluded.destination,
                        date_start = excluded.date_start,
                        date_end = excluded.date_end,
                        updated_at = excluded.updated_at
                    """,
                    (
                        user_id,
                        destination,
                        date_start.isoformat() if date_start is not None else None,
                        date_end.isoformat() if date_end is not None else None,
                        now.isoformat(),
                    ),
                )
                if airlines is not None:
                    self._connection.execute(
                        """
                        INSERT INTO user_airline_settings(
                            user_id, airlines, updated_at
                        ) VALUES (?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            airlines = excluded.airlines,
                            updated_at = excluded.updated_at
                        """,
                        (user_id, json.dumps(list(airlines)), now.isoformat()),
                    )
                else:
                    self._connection.execute(
                        "DELETE FROM user_airline_settings WHERE user_id = ?",
                        (user_id,),
                    )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def save_web_settings_bundle(
        self,
        user_id: str,
        *,
        destination: str,
        date_start: date,
        date_end: date,
        airlines: tuple[str, ...] | None,
        notify_enabled: bool,
        notify_time: str | None,
        notify_start_date: date | None,
        now: datetime,
    ) -> None:
        """Persist every settings-page field in one SQLite transaction.

        The web API validates the full candidate first; this guard still
        rejects invalid values before opening the write transaction so callers
        cannot leave a partially applied bundle. Disabling notify deletes the
        notify row (keeping today's daily-push state), matching ``disable_notify``.
        """
        if (
            not isinstance(destination, str)
            or not _AIRPORT_PATTERN.fullmatch(destination)
        ):
            raise ValueError("destination must be a 3-letter uppercase IATA code.")
        if not isinstance(date_start, date) or not isinstance(date_end, date):
            raise ValueError("date_start and date_end must be dates.")
        if date_start > date_end:
            raise ValueError("date_start must not be after date_end.")
        normalized_airlines = _normalize_stored_airlines(airlines)
        if not isinstance(notify_enabled, bool):
            raise ValueError("notify_enabled must be a boolean.")
        if notify_enabled:
            if (
                not isinstance(notify_time, str)
                or not NOTIFY_TIME_PATTERN.fullmatch(notify_time)
            ):
                raise ValueError("daily_time must use strict HH:MM (24-hour).")
            if not isinstance(notify_start_date, date):
                raise ValueError("start_date must be a date.")
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    """
                    INSERT INTO user_search_settings(
                        user_id, destination, date_start, date_end, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        destination = excluded.destination,
                        date_start = excluded.date_start,
                        date_end = excluded.date_end,
                        updated_at = excluded.updated_at
                    """,
                    (
                        user_id,
                        destination,
                        date_start.isoformat(),
                        date_end.isoformat(),
                        now.isoformat(),
                    ),
                )
                if normalized_airlines is not None:
                    self._connection.execute(
                        """
                        INSERT INTO user_airline_settings(
                            user_id, airlines, updated_at
                        ) VALUES (?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            airlines = excluded.airlines,
                            updated_at = excluded.updated_at
                        """,
                        (
                            user_id,
                            json.dumps(list(normalized_airlines)),
                            now.isoformat(),
                        ),
                    )
                else:
                    self._connection.execute(
                        "DELETE FROM user_airline_settings WHERE user_id = ?",
                        (user_id,),
                    )
                if notify_enabled:
                    assert notify_time is not None and notify_start_date is not None
                    self._connection.execute(
                        """
                        INSERT INTO user_notify_settings(
                            user_id, enabled, daily_time, start_date, updated_at
                        ) VALUES (?, 1, ?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            enabled = 1,
                            daily_time = excluded.daily_time,
                            start_date = excluded.start_date,
                            updated_at = excluded.updated_at
                        """,
                        (
                            user_id,
                            notify_time,
                            notify_start_date.isoformat(),
                            now.isoformat(),
                        ),
                    )
                else:
                    self._connection.execute(
                        "DELETE FROM user_notify_settings WHERE user_id = ?",
                        (user_id,),
                    )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def clear_user_search_settings(self, user_id: str) -> None:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "DELETE FROM user_search_settings WHERE user_id = ?",
                    (user_id,),
                )
                self._connection.execute(
                    "DELETE FROM user_airline_settings WHERE user_id = ?",
                    (user_id,),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def get_notify_setting(self, user_id: str) -> UserNotifySettings:
        """Return a validated per-user daily push setting (default disabled)."""
        with self._lock:
            row = self._connection.execute(
                """
                SELECT enabled, daily_time, start_date
                FROM user_notify_settings WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None:
            return UserNotifySettings()
        raw_enabled = row["enabled"]
        try:
            enabled = int(raw_enabled)
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring invalid stored notify enabled flag for %s: %r",
                mask_user_id(user_id),
                raw_enabled,
            )
            return UserNotifySettings()
        if enabled != 1:
            return UserNotifySettings()
        raw_time = row["daily_time"]
        raw_start = row["start_date"]
        if (
            not isinstance(raw_time, str)
            or not NOTIFY_TIME_PATTERN.fullmatch(raw_time)
            or not isinstance(raw_start, str)
            or not _DATE_PATTERN.fullmatch(raw_start)
        ):
            logger.warning(
                "Ignoring invalid stored notify setting for %s: %r %r",
                mask_user_id(user_id),
                raw_time,
                raw_start,
            )
            return UserNotifySettings()
        try:
            start_date = date.fromisoformat(raw_start)
        except ValueError:
            logger.warning(
                "Ignoring invalid stored notify setting for %s: %r %r",
                mask_user_id(user_id),
                raw_time,
                raw_start,
            )
            return UserNotifySettings()
        return UserNotifySettings(
            enabled=True,
            daily_time=raw_time,
            start_date=start_date,
        )

    def save_notify_setting(
        self,
        user_id: str,
        daily_time: str,
        start_date: date,
        now: datetime,
    ) -> None:
        if not isinstance(daily_time, str) or not NOTIFY_TIME_PATTERN.fullmatch(
            daily_time
        ):
            raise ValueError("daily_time must use strict HH:MM (24-hour).")
        if not isinstance(start_date, date):
            raise ValueError("start_date must be a date.")
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO user_notify_settings(
                    user_id, enabled, daily_time, start_date, updated_at
                ) VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    enabled = 1,
                    daily_time = excluded.daily_time,
                    start_date = excluded.start_date,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    daily_time,
                    start_date.isoformat(),
                    now.isoformat(),
                ),
            )

    def disable_notify(
        self, user_id: str, now: datetime | None = None
    ) -> None:
        """Turn off daily push and clear its time; keeps today's push state."""
        with self._lock:
            self._connection.execute(
                "DELETE FROM user_notify_settings WHERE user_id = ?",
                (user_id,),
            )

    def clear_notify_setting(
        self,
        user_id: str,
        local_date: date,
        now: datetime | None = None,
    ) -> None:
        """/reset: clear notify setting and today's daily push state."""
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "DELETE FROM user_notify_settings WHERE user_id = ?",
                    (user_id,),
                )
                self._connection.execute(
                    """
                    DELETE FROM user_daily_push_state
                    WHERE user_id = ? AND local_date = ?
                    """,
                    (user_id, local_date.isoformat()),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def claim_due_notify_users(
        self,
        local_date: date,
        hhmm: str,
        now: datetime,
        *,
        allowed_channels: Iterable[str] | None = None,
    ) -> tuple[str, ...]:
        """Atomically claim enabled, registered, due users for local_date/time."""
        if not isinstance(hhmm, str) or not NOTIFY_TIME_PATTERN.fullmatch(hhmm):
            raise ValueError("hhmm must use strict HH:MM (24-hour).")
        channels = (
            None
            if allowed_channels is None
            else tuple(dict.fromkeys(allowed_channels))
        )
        if channels is not None and not channels:
            return ()
        channel_filter = ""
        params: list[object] = [
            hhmm,
            local_date.isoformat(),
            local_date.isoformat(),
        ]
        if channels is not None:
            placeholders = ", ".join("?" for _ in channels)
            channel_filter = f" AND r.channel IN ({placeholders})"
            params.extend(channels)
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                rows = self._connection.execute(
                    f"""
                    SELECT n.user_id
                    FROM user_notify_settings n
                    JOIN registered_recipients r
                      ON (r.channel || ':' || r.user_id) = n.user_id
                    WHERE n.enabled = 1
                      AND n.daily_time = ?
                      AND n.start_date IS NOT NULL
                      AND n.start_date <= ?
                      AND NOT EXISTS (
                          SELECT 1 FROM user_daily_push_state s
                          WHERE s.user_id = n.user_id
                            AND s.local_date = ?
                      ){channel_filter}
                    ORDER BY r.id
                    """,
                    params,
                ).fetchall()
                claimed: list[str] = []
                for row in rows:
                    key = str(row["user_id"])
                    cursor = self._connection.execute(
                        """
                        INSERT OR IGNORE INTO user_daily_push_state(
                            user_id, local_date, status, updated_at
                        ) VALUES (?, ?, 'claimed', ?)
                        """,
                        (key, local_date.isoformat(), now.isoformat()),
                    )
                    if cursor.rowcount == 1:
                        claimed.append(key)
                self._connection.execute("COMMIT")
                return tuple(claimed)
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def get_daily_push_state(
        self, user_id: str, local_date: date
    ) -> str | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT status FROM user_daily_push_state
                WHERE user_id = ? AND local_date = ?
                """,
                (user_id, local_date.isoformat()),
            ).fetchone()
            return None if row is None else str(row["status"])

    def update_daily_push_state(
        self,
        user_id: str,
        local_date: date,
        status: str,
        now: datetime,
    ) -> bool:
        with self._lock:
            cursor = self._connection.execute(
                """
                UPDATE user_daily_push_state
                SET status = ?, updated_at = ?
                WHERE user_id = ? AND local_date = ?
                """,
                (status, now.isoformat(), user_id, local_date.isoformat()),
            )
            return cursor.rowcount == 1

    def record_daily_push_state(
        self,
        user_id: str,
        local_date: date,
        status: str,
        now: datetime,
    ) -> None:
        """Insert/update a state row (used for cross-midnight delivery dates)."""
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO user_daily_push_state(
                    user_id, local_date, status, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, local_date) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    local_date.isoformat(),
                    status,
                    now.isoformat(),
                ),
            )

    def is_recipient_registered(self, channel: str, user_id: str) -> bool:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT 1 FROM registered_recipients
                WHERE channel = ? AND user_id = ?
                LIMIT 1
                """,
                (channel, user_id),
            ).fetchone()
            return row is not None

    def delete_daily_push_state_if_claimed(
        self, user_id: str, local_date: date
    ) -> bool:
        with self._lock:
            cursor = self._connection.execute(
                """
                DELETE FROM user_daily_push_state
                WHERE user_id = ? AND local_date = ? AND status = 'claimed'
                """,
                (user_id, local_date.isoformat()),
            )
            return cursor.rowcount == 1

    def claim_webhook_event(self, event_id: str, now: datetime) -> bool:
        with self._lock:
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO webhook_events(event_id, seen_at) VALUES (?, ?)",
                (event_id, now.isoformat()),
            )
            return cursor.rowcount == 1

    def get_telegram_offset(self) -> int:
        """Last acknowledged Telegram update_id; 0 means none has been seen."""
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM telegram_poll_state WHERE key = ?",
                (_TELEGRAM_OFFSET_KEY,),
            ).fetchone()
            return 0 if row is None else int(row["value"])

    def save_telegram_offset(self, offset: int, now: datetime) -> None:
        """Persist the Telegram getUpdates offset (at-most-once delivery)."""
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO telegram_poll_state(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (_TELEGRAM_OFFSET_KEY, offset, now.isoformat()),
            )

    def create_web_short_token(
        self,
        token_hash: str,
        user_key: str,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        """Insert a short-lived web token hash and prune expired tokens."""
        now_us = _to_epoch_us(now)
        expires_us = _to_epoch_us(expires_at)
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "DELETE FROM line_web_short_tokens WHERE expires_at_us <= ?",
                    (now_us,),
                )
                self._connection.execute(
                    "DELETE FROM line_web_long_tokens WHERE expires_at_us <= ?",
                    (now_us,),
                )
                self._connection.execute(
                    """
                    INSERT INTO line_web_short_tokens(
                        token_hash, user_key, expires_at_us, used_at_us,
                        created_at_us
                    ) VALUES (?, ?, ?, NULL, ?)
                    """,
                    (token_hash, user_key, expires_us, now_us),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def consume_web_short_token(
        self, token_hash: str, now: datetime
    ) -> str | None:
        """Atomically mark a live short token used; return its bound user key."""
        now_us = _to_epoch_us(now)
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._connection.execute(
                    """
                    UPDATE line_web_short_tokens
                    SET used_at_us = ?
                    WHERE token_hash = ?
                      AND used_at_us IS NULL
                      AND expires_at_us > ?
                    """,
                    (now_us, token_hash, now_us),
                )
                if cursor.rowcount != 1:
                    self._connection.execute("ROLLBACK")
                    return None
                row = self._connection.execute(
                    "SELECT user_key FROM line_web_short_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                self._connection.execute("COMMIT")
                return None if row is None else str(row["user_key"])
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def create_web_long_token(
        self,
        token_hash: str,
        user_key: str,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        """Insert a long-lived web token hash; each exchange adds a new row."""
        now_us = _to_epoch_us(now)
        expires_us = _to_epoch_us(expires_at)
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO line_web_long_tokens(
                    token_hash, user_key, expires_at_us, created_at_us
                ) VALUES (?, ?, ?, ?)
                """,
                (token_hash, user_key, expires_us, now_us),
            )

    def get_web_long_token_user(
        self,
        token_hash: str,
        now: datetime,
        *,
        max_age: timedelta | None = None,
    ) -> str | None:
        """Return the bound user key for a live long token, else None.

        ``max_age`` caps every row's effective lifetime from its issue time, so
        tokens stored before a shorter TTL took effect are shortened on read
        without rewriting existing rows.
        """
        now_us = _to_epoch_us(now)
        with self._lock:
            if max_age is None:
                row = self._connection.execute(
                    """
                    SELECT user_key FROM line_web_long_tokens
                    WHERE token_hash = ? AND expires_at_us > ?
                    """,
                    (token_hash, now_us),
                ).fetchone()
            else:
                max_age_us = int(max_age.total_seconds() * 1_000_000)
                row = self._connection.execute(
                    """
                    SELECT user_key FROM line_web_long_tokens
                    WHERE token_hash = ?
                      AND expires_at_us > ?
                      AND created_at_us + ? > ?
                    """,
                    (token_hash, now_us, max_age_us, now_us),
                ).fetchone()
        return None if row is None else str(row["user_key"])

    def close(self) -> None:
        with self._lock:
            self._connection.close()


def _to_epoch_us(value: datetime) -> int:
    """Convert an aware datetime to UTC epoch microseconds (exact integers)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    delta = value.astimezone(timezone.utc) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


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
            mask_user_id(user_id),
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
            mask_user_id(user_id),
            raw_start,
            raw_end,
        )
        return None, None
    if start > end:
        logger.warning(
            "Ignoring invalid stored date range for %s: %r..%r",
            mask_user_id(user_id),
            raw_start,
            raw_end,
        )
        return None, None
    return start, end


def _normalize_stored_airlines(
    value: tuple[str, ...] | list[str] | None,
) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (tuple, list)):
        raise ValueError(
            "airlines must be a non-empty list of 2-character IATA airline codes."
        )
    codes: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not _AIRLINE_PATTERN.fullmatch(item):
            raise ValueError(
                "airlines must contain only 2-character uppercase airline codes."
            )
        codes.add(item)
    if not codes:
        raise ValueError("airlines must contain at least one airline.")
    return tuple(sorted(codes))


def _parse_stored_airlines(
    user_id: str, raw: object
) -> tuple[str, ...] | None:
    if not isinstance(raw, str) or not raw.strip():
        logger.warning(
            "Ignoring invalid stored airlines for %s: %r",
            mask_user_id(user_id),
            raw,
        )
        return None
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        decoded = None
    if not isinstance(decoded, list) or not decoded:
        logger.warning(
            "Ignoring invalid stored airlines for %s: %r",
            mask_user_id(user_id),
            raw,
        )
        return None
    codes: set[str] = set()
    for item in decoded:
        if not isinstance(item, str) or not _AIRLINE_PATTERN.fullmatch(item):
            logger.warning(
                "Ignoring invalid stored airlines for %s: %r",
                mask_user_id(user_id),
                raw,
            )
            return None
        codes.add(item)
    return tuple(sorted(codes))


def mask_user_id(user_id: str) -> str:
    """Mask a platform user id for logging (shared with the service layer)."""
    if len(user_id) <= 6:
        return "***"
    return f"{user_id[:3]}...{user_id[-3:]}"
