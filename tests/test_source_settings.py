from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers import (
    search_event_count,
    NOW,
    FakeFlightProvider,
    FakeLineClient,
    line_recipient,
    line_router,
    make_date_result,
    make_offer,
    make_settings,
    seed_notify_setting,
)
from travelbot.bot.base import LINE_CHANNEL
from travelbot.bot.line import build_offer_bubble
from travelbot.criteria import (
    SearchValidationError,
    normalize_source,
    normalize_stored_overrides,
    recover_effective_criteria,
    resolve_criteria,
)
from travelbot.models import SearchCriteria, UserSearchSettings
from travelbot.provider import (
    FlightSourceNotConfigured,
    RoutingFlightProvider,
)
from travelbot.service import TravelBotService
from travelbot.sources import offer_source_label
from travelbot.store import NotificationStore

DEFAULT_START = NOW.date() + timedelta(days=1)
DEFAULT_END = DEFAULT_START + timedelta(days=7)
QUERY_TOKEN = "test-query-token-0123456789abcdef"


class RecordingSourceProvider:
    def __init__(self, source_label: str, *, configured: bool = True) -> None:
        self.source_label = source_label
        self.configured = configured
        self.plans: list[SearchCriteria] = []
        self.closed = False

    async def search(self, criteria, *, now, max_stops=None):
        self.plans.append(criteria)
        return (
            make_date_result(
                criteria.date_start,
                return_date=criteria.date_end,
                offers=(
                    make_offer(
                        departure_date=criteria.date_start,
                        return_date=criteria.date_end,
                        source=self.source_label,
                    ),
                ),
            ),
        )

    async def close(self):
        self.closed = True


class SourceValueAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state.sqlite3"
        self.settings = make_settings(Path(self.temp_dir.name))
        self.now = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_AC6_source_normalization_canonical_values_and_errors(self) -> None:
        self.assertEqual(normalize_source("google"), "google")
        self.assertEqual(normalize_source(" Skyscanner "), "skyscanner")
        for bad in (None, "", "  ", "other", 1, True, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(SearchValidationError) as raised:
                    normalize_source(bad)
                self.assertEqual(raised.exception.field, "source")

    def test_AC5_AC6_criteria_resolution_and_normalization_preserve_source(self) -> None:
        default = resolve_criteria(
            self.settings, UserSearchSettings(), today=date(2026, 12, 14)
        )
        self.assertEqual(default.source, "skyscanner")
        self.assertIn("skyscanner", default.as_key())
        self.assertEqual(default.as_key()[-1], "skyscanner")
        explicit_google = resolve_criteria(
            self.settings,
            UserSearchSettings(source="google"),
            today=date(2026, 12, 14),
        )
        self.assertEqual(explicit_google.source, "google")
        self.assertNotEqual(default.as_key(), explicit_google.as_key())

        scanner = resolve_criteria(
            self.settings,
            UserSearchSettings(source="skyscanner"),
            today=date(2026, 12, 14),
        )
        self.assertEqual(scanner.source, "skyscanner")
        self.assertEqual(default.as_key(), scanner.as_key())

        normalized, changed = normalize_stored_overrides(
            UserSearchSettings(source="skyscanner"), today=date(2026, 12, 14)
        )
        self.assertFalse(changed)
        self.assertEqual(normalized.source, "skyscanner")
        invalid, changed = normalize_stored_overrides(
            UserSearchSettings(source="bogus"), today=date(2026, 12, 14)
        )
        self.assertTrue(changed)
        self.assertIsNone(invalid.source)
        recovered = recover_effective_criteria(
            self.settings, UserSearchSettings(source="skyscanner"), today=date(2026, 12, 14)
        )
        self.assertEqual(recovered.source, "skyscanner")
        fallback = recover_effective_criteria(
            self.settings, UserSearchSettings(source="bogus"), today=date(2026, 12, 14)
        )
        self.assertEqual(fallback.source, "skyscanner")

        with self.assertRaises(SearchValidationError) as raised:
            from travelbot.criteria import validate_criteria

            validate_criteria(
                SearchCriteria(
                    origin="TPE",
                    destination="FUK",
                    date_start=date(2026, 12, 20),
                    date_end=date(2026, 12, 27),
                    source="SKYSCANNER",
                ),
                today=date(2026, 12, 14),
            )
        self.assertEqual(raised.exception.field, "source")

        # Normalizing an expired stored override persists the route/source
        # intact instead of silently resetting to Google.
        store = self.make_store()
        service = TravelBotService(
            self.settings,
            FakeFlightProvider(),
            line_router(FakeLineClient()),
            store,
            clock=lambda: self.now,
        )
        store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2026, 12, 10),
                date_end=date(2026, 12, 17),
                source="skyscanner",
            ),
            self.now,
        )
        criteria = service.effective_criteria(
            line_recipient("U-a"), today=date(2026, 12, 14)
        )
        self.assertEqual(criteria.source, "skyscanner")
        self.assertEqual(criteria.destination, "KIX")
        saved = store.get_user_search_settings("line:U-a")
        self.assertEqual(saved.source, "skyscanner")
        self.assertGreaterEqual(saved.date_start or date.min, date(2026, 12, 15))

    def make_store(self) -> NotificationStore:
        store = NotificationStore(self.path)
        self.addCleanup(store.close)
        return store

    def test_AC6_store_persists_source_and_validates_invalid_values(self) -> None:
        store = self.make_store()
        self.assertEqual(store.get_user_search_settings("line:U-a"), UserSearchSettings())
        store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(source="skyscanner"),
            self.now,
        )
        self.assertEqual(
            store.get_user_search_settings("line:U-a").source, "skyscanner"
        )
        with self.assertRaises(ValueError):
            store.save_user_search_settings(
                "line:U-a", UserSearchSettings(source="bogus"), self.now
            )
        self.assertEqual(
            store.get_user_search_settings("line:U-a").source, "skyscanner"
        )

        # Corrupted stored values are logged and ignored (default skyscanner).
        store._connection.execute(
            "UPDATE user_search_settings SET source = ? WHERE user_id = ?",
            ("bad", "line:U-a"),
        )
        with self.assertLogs("travelbot.store", level="WARNING") as logs:
            self.assertIsNone(store.get_user_search_settings("line:U-a").source)
        self.assertIn("Ignoring invalid stored source", "\n".join(logs.output))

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
            source="skyscanner",
        )
        self.assertEqual(
            store.get_user_search_settings("line:U-web").source, "skyscanner"
        )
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
                source="bad",
            )
        saved = store.get_user_search_settings("line:U-web")
        self.assertEqual(saved.destination, "KIX")
        self.assertEqual(saved.source, "skyscanner")
        reopened = NotificationStore(self.path)
        try:
            self.assertEqual(
                reopened.get_user_search_settings("line:U-web").source,
                "skyscanner",
            )
        finally:
            reopened.close()

    def test_AC6_additive_source_column_for_old_and_current_v3_databases(self) -> None:
        for has_max_stops in (False, True):
            with self.subTest(has_max_stops=has_max_stops):
                path = Path(self.temp_dir.name) / f"v3-{has_max_stops}.sqlite3"
                connection = sqlite3.connect(path)
                with connection:
                    extra = ",\n max_stops INTEGER" if has_max_stops else ""
                    connection.executescript(
                        f"""
                        CREATE TABLE user_search_settings (
                            user_id TEXT PRIMARY KEY,
                            destination TEXT,
                            date_start TEXT,
                            date_end TEXT{extra},
                            updated_at TEXT NOT NULL
                        );
                        INSERT INTO user_search_settings(
                            user_id, destination, date_start, date_end
                            {', max_stops' if has_max_stops else ''}, updated_at
                        ) VALUES (
                            'line:U-old', 'KIX', '2027-02-08', '2027-02-15'
                            {', 1' if has_max_stops else ''}, '2026-12-14T09:00:00+08:00'
                        );
                        PRAGMA user_version = 3;
                        """
                    )
                connection.close()
                store = NotificationStore(path)
                try:
                    columns = {
                        row[1]
                        for row in store._connection.execute(
                            "PRAGMA table_info(user_search_settings)"
                        )
                    }
                    self.assertIn("max_stops", columns)
                    self.assertIn("source", columns)
                    self.assertEqual(
                        store._connection.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0],
                        3,
                    )
                    old = store.get_user_search_settings("line:U-old")
                    self.assertEqual(old.destination, "KIX")
                    self.assertIsNone(old.source)
                    self.assertEqual(old.max_stops, 1 if has_max_stops else None)
                    store.save_user_search_settings(
                        "line:U-old",
                        UserSearchSettings(source="skyscanner"),
                        self.now,
                    )
                finally:
                    store.close()
                reopened = NotificationStore(path)
                try:
                    self.assertEqual(
                        reopened.get_user_search_settings("line:U-old").source,
                        "skyscanner",
                    )
                finally:
                    reopened.close()


class SourceRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_AC5_router_selects_provider_and_close_closes_all(self) -> None:
        google = RecordingSourceProvider("Google Flights")
        scanner = RecordingSourceProvider("Skyscanner")
        router = RoutingFlightProvider({"google": google, "skyscanner": scanner})
        self.assertTrue(router.configured)
        self.assertIs(router.provider_for("skyscanner"), scanner)
        self.assertIsNone(router.provider_for("unknown"))
        result = await router.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=DEFAULT_START,
                date_end=DEFAULT_END,
                source="skyscanner",
            ),
            now=NOW,
        )
        self.assertEqual(result[0].offers[0].source, "Skyscanner")
        self.assertEqual(len(scanner.plans), 1)
        self.assertEqual(google.plans, [])
        with self.assertRaises(FlightSourceNotConfigured):
            await router.search(
                SearchCriteria(
                    origin="TPE",
                    destination="FUK",
                    date_start=DEFAULT_START,
                    date_end=DEFAULT_END,
                    source="unknown",
                ),
                now=NOW,
            )
        await router.close()
        self.assertTrue(google.closed)
        self.assertTrue(scanner.closed)

        unconfigured_router = RoutingFlightProvider(
            {"google": RecordingSourceProvider("Google Flights", configured=False)}
        )
        self.assertFalse(unconfigured_router.configured)
        with self.assertRaises(FlightSourceNotConfigured):
            await unconfigured_router.search(
                SearchCriteria(
                    origin="TPE",
                    destination="FUK",
                    date_start=DEFAULT_START,
                    date_end=DEFAULT_END,
                ),
                now=NOW,
            )

    async def test_AC5_service_cache_and_quota_are_separate_per_source(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        settings = make_settings(Path(temp_dir.name))
        store = NotificationStore(Path(temp_dir.name) / "state.sqlite3")
        self.addCleanup(store.close)
        google = RecordingSourceProvider("Google Flights")
        scanner = RecordingSourceProvider("Skyscanner")
        router = RoutingFlightProvider({"google": google, "skyscanner": scanner})
        service = TravelBotService(
            settings,
            router,
            line_router(FakeLineClient()),
            store,
            clock=lambda: NOW,
        )
        store.save_user_search_settings(
            "line:U-a",
            UserSearchSettings(
                date_start=DEFAULT_START,
                date_end=DEFAULT_END,
                source="skyscanner",
            ),
            NOW,
        )
        store.save_user_search_settings(
            "line:U-b",
            UserSearchSettings(
                date_start=DEFAULT_START,
                date_end=DEFAULT_END,
                source="google",
            ),
            NOW,
        )
        criteria_a = service.effective_criteria(
            line_recipient("U-a"), today=NOW.date()
        )
        criteria_b = service.effective_criteria(
            line_recipient("U-b"), today=NOW.date()
        )
        self.assertEqual(criteria_a.source, "skyscanner")
        self.assertEqual(criteria_b.source, "google")
        outcome_a = await service.search(manual=True, criteria=criteria_a)
        self.assertEqual(outcome_a.status, "results")
        self.assertEqual(outcome_a.offers[0].source, "Skyscanner")
        self.assertEqual(len(scanner.plans), 1)
        self.assertEqual(google.plans, [])

        cached_a = await service.search(manual=True, criteria=criteria_a)
        self.assertEqual(cached_a, outcome_a)
        self.assertEqual(len(scanner.plans), 1)
        self.assertEqual(search_event_count(store), 1)

        outcome_b = await service.search(manual=True, criteria=criteria_b)
        self.assertEqual(outcome_b.status, "results")
        self.assertEqual(outcome_b.offers[0].source, "Google Flights")
        self.assertEqual(len(google.plans), 1)
        self.assertEqual(google.plans[0].source, "google")
        self.assertEqual(search_event_count(store), 2)

    async def test_AC5_daily_push_groups_and_routes_by_source(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        settings = make_settings(Path(temp_dir.name))
        store = NotificationStore(Path(temp_dir.name) / "state.sqlite3")
        self.addCleanup(store.close)
        line = FakeLineClient()
        google = RecordingSourceProvider("Google Flights")
        scanner = RecordingSourceProvider("Skyscanner")
        router = RoutingFlightProvider({"google": google, "skyscanner": scanner})
        service = TravelBotService(
            settings,
            router,
            line_router(line),
            store,
            clock=lambda: NOW,
        )
        for key, source in (("line:U-a", None), ("line:U-b", "google")):
            store.register_recipient(LINE_CHANNEL, key.split(":", 1)[1], NOW)
            store.save_user_search_settings(
                key,
                UserSearchSettings(
                    date_start=DEFAULT_START,
                    date_end=DEFAULT_END,
                    source=source,
                ),
                NOW,
            )
            seed_notify_setting(
                store, key, "09:00", NOW.date(), NOW
            )
        result = await service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(len(scanner.plans), 1)
        self.assertEqual(len(google.plans), 1)
        self.assertEqual(scanner.plans[0].source, "skyscanner")
        self.assertEqual(google.plans[0].source, "google")
        self.assertEqual(len(line.push_requests), 2)
        # Different sources form separate delivery groups, each claiming
        # one provider search for the day.
        self.assertEqual(search_event_count(store), 2)


class SourceCopyTests(unittest.TestCase):
    def test_AC7_line_copy_follows_offer_source_with_google_unchanged(self) -> None:
        google_offer = make_offer(source="Google Flights")
        bubble = build_offer_bubble(google_offer)
        text = json.dumps(bubble["body"], ensure_ascii=False)
        self.assertIn("來源：Google Flights", text)
        self.assertIn("回程航班明細以 Google Flights 為準", text)
        action = bubble["footer"]["contents"][0]["action"]
        self.assertEqual(action["label"], "查看 Google Flights")

        scanner_offer = make_offer(
            source="Skyscanner",
            booking_url=(
                "https://www.skyscanner.com.tw/transport/flights/tpe/fuk/"
                "261230/270106/?adults=1&currency=TWD&locale=zh-TW"
            ),
        )
        bubble = build_offer_bubble(scanner_offer)
        text = json.dumps(bubble["body"], ensure_ascii=False)
        self.assertIn("來源：Skyscanner", text)
        self.assertIn("回程航班明細以 Skyscanner 為準", text)
        self.assertNotIn("Google Flights", text)
        action = bubble["footer"]["contents"][0]["action"]
        self.assertEqual(action["label"], "查看 Skyscanner")
        self.assertEqual(action["uri"], scanner_offer.booking_url)

        elided = build_offer_bubble(make_offer(source=""))
        self.assertEqual(
            elided["footer"]["contents"][0]["action"]["label"], "查看 Google Flights"
        )
        self.assertEqual(offer_source_label("  "), "Google Flights")


if __name__ == "__main__":
    unittest.main()
