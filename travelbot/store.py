from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# The dedup-history table only exists in the pre-overhaul schema; seeing it
# means this database file predates the redesign and everything in it is
# legacy data the redesign deliberately discards (dedup history, per-route
# run logs keyed by the removed monitor id).
_LEGACY_MARKER_TABLE = "notified_offers"
_KNOWN_TABLES = (
    "schedule_runs",
    "notified_offers",
    "webhook_events",
    "source_budget_daily",
    "schedule_route_runs",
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
    upstream_requests INTEGER NOT NULL DEFAULT 0,
    manual_queries INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


class NotificationStore:
    """SQLite store for schedule idempotency, webhook dedup, and source budgets.

    Older deployments kept per-offer dedup history and per-route run logs in
    this file; both mechanisms are gone and their table shapes are
    incompatible with the current code. On startup, the presence of the old
    ``notified_offers`` table marks a legacy database: every known table is
    dropped and recreated, discarding all data (a deliberate reset — nothing
    in the old schema is worth migrating, and a half-migrated file would fail
    at query time, not at startup). Fresh databases are created as usual.
    """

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
            self._reset_legacy_schema()
            self._connection.executescript(_SCHEMA)

    def _reset_legacy_schema(self) -> None:
        """Drop and rebuild legacy tables when the pre-overhaul schema is found."""
        if not self._table_exists(_LEGACY_MARKER_TABLE):
            return
        logger.warning(
            "Legacy database schema detected at %s; dropping known tables and "
            "recreating the schema (all existing data is discarded by design).",
            self.path,
        )
        for table in _KNOWN_TABLES:
            self._connection.execute(f"DROP TABLE IF EXISTS {table}")

    def _table_exists(self, table: str) -> bool:
        row = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        return row is not None

    def claim_schedule_run(self, local_date: date, now: datetime) -> bool:
        """Claim at most one scheduled attempt per local calendar day."""
        with self._lock:
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO schedule_runs(local_date, status, updated_at)
                VALUES (?, 'running', ?)
                """,
                (local_date.isoformat(), now.isoformat()),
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

    def claim_manual_query(
        self, local_date: date, now: datetime, *, daily_limit: int = 3
    ) -> bool:
        """Atomically count a manual search, surviving restarts and concurrent tasks."""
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

    def reserve_upstream_requests(
        self,
        local_date: date,
        count: int,
        now: datetime,
        *,
        daily_limit: int = 40,
    ) -> bool:
        """Reserve requests before I/O; failed requests remain counted."""
        if count <= 0:
            raise ValueError("Reserved request count must be positive.")
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_budget_row(local_date, now)
                row = self._connection.execute(
                    "SELECT upstream_requests FROM source_budget_daily WHERE local_date = ?",
                    (local_date.isoformat(),),
                ).fetchone()
                if int(row["upstream_requests"]) + count > daily_limit:
                    self._connection.execute("ROLLBACK")
                    return False
                self._connection.execute(
                    """
                    UPDATE source_budget_daily
                    SET upstream_requests = upstream_requests + ?, updated_at = ?
                    WHERE local_date = ?
                    """,
                    (count, now.isoformat(), local_date.isoformat()),
                )
                self._connection.execute("COMMIT")
                return True
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def budget_usage(self, local_date: date) -> tuple[int, int]:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT upstream_requests, manual_queries
                FROM source_budget_daily WHERE local_date = ?
                """,
                (local_date.isoformat(),),
            ).fetchone()
            if row is None:
                return (0, 0)
            return (int(row["upstream_requests"]), int(row["manual_queries"]))

    def _ensure_budget_row(self, local_date: date, now: datetime) -> None:
        self._connection.execute(
            """
            INSERT OR IGNORE INTO source_budget_daily(
                local_date, upstream_requests, manual_queries, updated_at
            ) VALUES (?, 0, 0, ?)
            """,
            (local_date.isoformat(), now.isoformat()),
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
