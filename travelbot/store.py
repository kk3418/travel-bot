from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path

from .models import RouteSearchResult


class NotificationStore:
    """SQLite store for delivery idempotency, route status, and source budgets."""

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
            self._connection.executescript(
                """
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
            )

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

    def record_schedule_route_statuses(
        self,
        local_date: date,
        results: tuple[RouteSearchResult, ...],
        now: datetime,
    ) -> None:
        with self._lock:
            self._connection.executemany(
                """
                INSERT INTO schedule_route_runs(
                    local_date, monitor_id, origin, destination,
                    status, error_message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(local_date, monitor_id, origin, destination) DO UPDATE SET
                    status = excluded.status,
                    error_message = excluded.error_message,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        local_date.isoformat(),
                        result.monitor_id,
                        result.origin,
                        result.destination,
                        result.status,
                        result.error_message,
                        now.isoformat(),
                    )
                    for result in results
                ],
            )

    def schedule_route_statuses(
        self, local_date: date
    ) -> tuple[tuple[str, str, str, str, str], ...]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT monitor_id, origin, destination, status,
                       COALESCE(error_message, '')
                FROM schedule_route_runs
                WHERE local_date = ?
                ORDER BY monitor_id, origin, destination
                """,
                (local_date.isoformat(),),
            ).fetchall()
            return tuple(tuple(str(value) for value in row) for row in rows)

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

    def lowest_notified_price(self, identity: str) -> int | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT lowest_price_twd FROM notified_offers WHERE identity = ?",
                (identity,),
            ).fetchone()
            return None if row is None else int(row["lowest_price_twd"])

    def record_notified(self, identity: str, price_twd: int, now: datetime) -> None:
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO notified_offers(identity, lowest_price_twd, last_notified_at)
                VALUES (?, ?, ?)
                ON CONFLICT(identity) DO UPDATE SET
                    lowest_price_twd = MIN(lowest_price_twd, excluded.lowest_price_twd),
                    last_notified_at = excluded.last_notified_at
                """,
                (identity, price_twd, now.isoformat()),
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
