from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path


class NotificationStore:
    """Small SQLite store for schedule idempotency and notified fare history."""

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
