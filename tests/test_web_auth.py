from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from tests.helpers import NOW_LATER as NOW
from travelbot.store import NotificationStore
from travelbot.web_auth import (
    LONG_TOKEN_TTL,
    SHORT_TOKEN_TTL,
    LineWebAuth,
    build_settings_url,
    hash_token,
)


class LineWebAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.store = NotificationStore(self.path)
        self.auth = LineWebAuth(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def test_short_token_is_hashed_30_min_and_exchanged_for_7_day_long(self) -> None:
        self.assertEqual(SHORT_TOKEN_TTL, timedelta(minutes=30))
        self.assertEqual(LONG_TOKEN_TTL, timedelta(days=7))
        short = self.auth.issue_short_token("line:U-1", now=NOW)
        self.assertGreaterEqual(len(short), 32)
        row = self.store._connection.execute(
            "SELECT token_hash, user_key, expires_at_us, used_at_us "
            "FROM line_web_short_tokens"
        ).fetchone()
        self.assertEqual(row["token_hash"], hash_token(short))
        self.assertNotEqual(row["token_hash"], short)
        self.assertEqual(row["user_key"], "line:U-1")
        self.assertIsNone(row["used_at_us"])
        self.assertEqual(
            row["expires_at_us"],
            int((NOW + timedelta(minutes=30)).timestamp() * 1_000_000),
        )

        result = self.auth.exchange_short_token(
            short, now=NOW + timedelta(minutes=29, seconds=59)
        )
        self.assertIsNotNone(result)
        long_token, expires_at = result
        self.assertEqual(expires_at, NOW + timedelta(minutes=29, seconds=59, days=7))
        self.assertNotEqual(long_token, short)
        long_row = self.store._connection.execute(
            "SELECT token_hash, user_key, expires_at_us FROM line_web_long_tokens"
        ).fetchone()
        self.assertEqual(long_row["token_hash"], hash_token(long_token))
        self.assertNotEqual(long_row["token_hash"], long_token)
        self.assertEqual(long_row["user_key"], "line:U-1")
        self.assertEqual(
            self.auth.authenticate_long_token(long_token, now=expires_at), None
        )
        self.assertEqual(
            self.auth.authenticate_long_token(
                long_token, now=expires_at - timedelta(microseconds=1)
            ),
            "line:U-1",
        )

    def test_AC11_short_token_is_single_use_and_expires_at_30_minutes(self) -> None:
        short = self.auth.issue_short_token("line:U-1", now=NOW)
        first = self.auth.exchange_short_token(short, now=NOW)
        self.assertIsNotNone(first)
        self.assertIsNone(
            self.auth.exchange_short_token(short, now=NOW + timedelta(seconds=1))
        )

        expired = self.auth.issue_short_token("line:U-2", now=NOW)
        self.assertIsNone(
            self.auth.exchange_short_token(
                expired, now=NOW + timedelta(minutes=30)
            )
        )
        self.assertIsNotNone(
            self.auth.exchange_short_token(
                expired, now=NOW + timedelta(minutes=30) - timedelta(microseconds=1)
            )
        )

    def test_AC11_each_exchange_adds_independent_long_token(self) -> None:
        first_short = self.auth.issue_short_token("line:U-1", now=NOW)
        first = self.auth.exchange_short_token(first_short, now=NOW)
        second_short = self.auth.issue_short_token("line:U-1", now=NOW)
        second = self.auth.exchange_short_token(second_short, now=NOW)
        assert first is not None and second is not None
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(
            self.auth.authenticate_long_token(first[0], now=NOW), "line:U-1"
        )
        self.assertEqual(
            self.auth.authenticate_long_token(second[0], now=NOW), "line:U-1"
        )

    def test_AC11_concurrent_exchange_allows_only_one_winner(self) -> None:
        short = self.auth.issue_short_token("line:U-1", now=NOW)

        def attempt() -> object:
            return self.auth.exchange_short_token(short, now=NOW)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: attempt(), range(4)))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM line_web_long_tokens"
            ).fetchone()[0],
            1,
        )

    def test_invalid_short_and_long_tokens_are_rejected(self) -> None:
        for token in ("", "unknown", "x" * 513):
            self.assertIsNone(self.auth.exchange_short_token(token, now=NOW))
        for token in ("", "unknown", "x" * 513):
            self.assertIsNone(self.auth.authenticate_long_token(token, now=NOW))
        short = self.auth.issue_short_token("line:U-1", now=NOW)
        self.assertIsNone(
            self.auth.exchange_short_token(" " + short, now=NOW)
        )

    def test_AC11_tokens_survive_store_reopen(self) -> None:
        short = self.auth.issue_short_token("line:U-1", now=NOW)
        result = self.auth.exchange_short_token(short, now=NOW)
        assert result is not None
        long_token, _ = result
        self.store.close()
        reopened = NotificationStore(self.path)
        try:
            auth = LineWebAuth(reopened)
            self.assertEqual(
                auth.authenticate_long_token(long_token, now=NOW), "line:U-1"
            )
            self.assertIsNone(auth.exchange_short_token(short, now=NOW))
        finally:
            reopened.close()
            self.store = NotificationStore(self.path)

    def test_build_settings_url_puts_token_in_fragment(self) -> None:
        url = build_settings_url("https://line.example.test", "abcDEF_-")
        self.assertEqual(
            url, "https://line.example.test/line/settings#token=abcDEF_-"
        )

    def test_long_tokens_are_channel_neutral_user_keys(self) -> None:
        short = self.auth.issue_short_token("telegram:777", now=NOW)
        result = self.auth.exchange_short_token(short, now=NOW)
        assert result is not None
        long_token, expires_at = result
        self.assertEqual(expires_at, NOW + timedelta(days=7))
        self.assertEqual(
            self.auth.authenticate_long_token(long_token, now=NOW),
            "telegram:777",
        )

    def test_AC3_existing_long_tokens_are_capped_at_created_plus_7d(self) -> None:
        created = NOW - timedelta(days=7, hours=1)
        self.store.create_web_long_token(
            hash_token("old-7d"),
            "telegram:1",
            created + timedelta(days=7),
            created,
        )
        self.assertIsNone(
            self.auth.authenticate_long_token("old-7d", now=NOW)
        )

        recent_created = NOW - timedelta(hours=2)
        self.store.create_web_long_token(
            hash_token("recent-7d"),
            "telegram:2",
            recent_created + timedelta(days=7),
            recent_created,
        )
        self.assertEqual(
            self.auth.authenticate_long_token("recent-7d", now=NOW),
            "telegram:2",
        )
        cutoff = recent_created + timedelta(days=7)
        self.assertEqual(
            self.auth.authenticate_long_token(
                "recent-7d", now=cutoff - timedelta(microseconds=1)
            ),
            "telegram:2",
        )
        self.assertIsNone(
            self.auth.authenticate_long_token("recent-7d", now=cutoff)
        )

        early_expiry = recent_created + timedelta(hours=1)
        self.store.create_web_long_token(
            hash_token("early-expiry"),
            "line:U-early",
            early_expiry,
            recent_created,
        )
        self.assertEqual(
            self.auth.authenticate_long_token(
                "early-expiry",
                now=early_expiry - timedelta(microseconds=1),
            ),
            "line:U-early",
        )
        self.assertIsNone(
            self.auth.authenticate_long_token(
                "early-expiry", now=early_expiry
            )
        )

        boundary_created = NOW - timedelta(days=7)
        self.store.create_web_long_token(
            hash_token("boundary-7d"),
            "line:U-boundary",
            boundary_created + timedelta(days=7),
            boundary_created,
        )
        self.assertEqual(
            self.auth.authenticate_long_token(
                "boundary-7d", now=NOW - timedelta(microseconds=1)
            ),
            "line:U-boundary",
        )
        self.assertIsNone(
            self.auth.authenticate_long_token("boundary-7d", now=NOW)
        )

        # expires_at is still in the future, but created_at + 7 days has
        # already passed: only the read-time max_age cap rejects it.
        self.store.create_web_long_token(
            hash_token("cap-only-7d"),
            "telegram:3",
            NOW + timedelta(days=3),
            NOW - timedelta(days=8),
        )
        self.assertIsNone(
            self.auth.authenticate_long_token("cap-only-7d", now=NOW)
        )


if __name__ == "__main__":
    unittest.main()
