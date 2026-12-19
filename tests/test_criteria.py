from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

from tests.helpers import make_settings
from travelbot.criteria import (
    SearchValidationError,
    default_criteria,
    default_date_range,
    normalize_destination,
    parse_date_value,
    parse_trip_days_value,
    recover_effective_criteria,
    repair_user_settings,
    resolve_criteria,
    validate_criteria,
)
from travelbot.models import SearchCriteria, UserSearchSettings


class DefaultDateRangeTests(unittest.TestCase):
    def test_AC1_default_range_is_tomorrow_for_14_days(self) -> None:
        self.assertEqual(
            default_date_range(date(2026, 12, 16)),
            (date(2026, 12, 17), date(2026, 12, 30)),
        )
        self.assertEqual(
            default_date_range(date(2026, 12, 14)),
            (date(2026, 12, 15), date(2026, 12, 28)),
        )

    def test_AC2_month_end_year_end_and_leap_day_boundaries(self) -> None:
        cases = (
            (date(2027, 1, 31), date(2027, 2, 1), date(2027, 2, 14)),
            (date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 14)),
            (date(2027, 2, 28), date(2027, 3, 1), date(2027, 3, 14)),
            (date(2028, 2, 28), date(2028, 2, 29), date(2028, 3, 13)),
            (date(2028, 2, 29), date(2028, 3, 1), date(2028, 3, 14)),
        )
        for today, expected_start, expected_end in cases:
            with self.subTest(today=today):
                self.assertEqual(
                    default_date_range(today),
                    (expected_start, expected_end),
                )
                self.assertEqual(
                    (expected_end - expected_start).days + 1, 14
                )


class ParsingTests(unittest.TestCase):
    def test_destination_normalizes_and_rejects_invalid_or_origin(self) -> None:
        self.assertEqual(normalize_destination(" fuk ", origin="TPE"), "FUK")
        for value in ("", "FU", "FUKK", "F1K", "１２３"):
            with self.subTest(value=value):
                with self.assertRaises(SearchValidationError) as raised:
                    normalize_destination(value, origin="TPE")
                self.assertEqual(raised.exception.field, "destination")
        with self.assertRaises(SearchValidationError) as raised:
            normalize_destination("tpe", origin="TPE")
        self.assertEqual(raised.exception.field, "destination")

    def test_trip_days_accepts_ascii_digits_within_bounds(self) -> None:
        self.assertEqual(parse_trip_days_value("2"), 2)
        self.assertEqual(parse_trip_days_value(" 14 "), 14)
        self.assertEqual(parse_trip_days_value("06"), 6)
        for value in ("", "1", "15", "abc", "6.0", "+6", "-6", "６", "9" * 5000):
            with self.subTest(value=value[:20]):
                with self.assertRaises(SearchValidationError) as raised:
                    parse_trip_days_value(value)
                self.assertEqual(raised.exception.field, "trip_days")

    def test_date_requires_strict_iso_format(self) -> None:
        self.assertEqual(
            parse_date_value("2027-02-08", field="date_start"),
            date(2027, 2, 8),
        )
        for value in (
            "2027-2-8",
            "20270208",
            "2027/02/08",
            "2027-02-30",
            "not-a-date",
            "2027-02-08T00:00:00",
        ):
            with self.subTest(value=value):
                with self.assertRaises(SearchValidationError) as raised:
                    parse_date_value(value, field="date_end")
                self.assertEqual(raised.exception.field, "date_end")


class CriteriaValidationTests(unittest.TestCase):
    def test_accepts_boundary_rules(self) -> None:
        validate_criteria(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
                trip_days=14,
            )
        )
        validate_criteria(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 9),
                trip_days=2,
            )
        )

    def test_rejects_range_over_14_days_reversed_dates_and_days_over_range(
        self,
    ) -> None:
        cases = (
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 8), date(2027, 2, 22), 6
                ),
                "date_end",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 9), date(2027, 2, 8), 2
                ),
                "date_start",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 8), date(2027, 2, 13), 7
                ),
                "trip_days",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 8), date(2027, 2, 8), 2
                ),
                "trip_days",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 8), date(2027, 2, 21), 1
                ),
                "trip_days",
            ),
            (
                SearchCriteria(
                    "TPE", "TPE", date(2027, 2, 8), date(2027, 2, 21), 6
                ),
                "destination",
            ),
        )
        for criteria, field in cases:
            with self.subTest(criteria=criteria):
                with self.assertRaises(SearchValidationError) as raised:
                    validate_criteria(criteria)
                self.assertEqual(raised.exception.field, field)


class ResolveCriteriaTests(unittest.TestCase):
    def test_resolves_config_defaults_and_dynamic_dates(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = default_criteria(
            settings, today=date(2026, 12, 16)
        )
        self.assertEqual(criteria.origin, "TPE")
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.trip_days, 6)
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 30))

    def test_applies_per_field_overrides(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = resolve_criteria(
            settings,
            UserSearchSettings(
                destination="KIX",
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
            today=date(2026, 12, 16),
        )
        self.assertEqual(criteria.destination, "KIX")
        self.assertEqual(criteria.trip_days, 8)
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 2, 21))

    def test_unset_date_override_uses_dynamic_default_not_partial_pair(
        self,
    ) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = resolve_criteria(
            settings,
            UserSearchSettings(destination="KIX", date_start=date(2027, 2, 8)),
            today=date(2026, 12, 16),
        )
        self.assertEqual(criteria.destination, "KIX")
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 30))


class RecoveryCriteriaTests(unittest.TestCase):
    def test_drops_destination_override_conflicting_with_new_origin(self) -> None:
        settings = make_settings(
            Path("/tmp"), origin="KIX", destination="FUK", trip_days=6
        )
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(destination="KIX"),
            today=date(2026, 12, 16),
        )
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 30))
        self.assertEqual(criteria.trip_days, 6)

    def test_preserves_explicit_dates_and_clamps_fallback_trip_days(
        self,
    ) -> None:
        settings = make_settings(Path("/tmp"), trip_days=10)
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
            today=date(2026, 12, 16),
        )
        self.assertEqual(criteria.destination, "KIX")
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 2, 14))
        self.assertEqual(criteria.trip_days, 7)

    def test_conflicting_explicit_overrides_keep_trip_days_default_dates(
        self,
    ) -> None:
        settings = make_settings(Path("/tmp"), trip_days=6)
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(
                trip_days=8,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
            today=date(2026, 12, 16),
        )
        self.assertEqual(criteria.trip_days, 8)
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 30))

    def test_one_day_stored_dates_fall_back_to_dynamic_default(self) -> None:
        settings = make_settings(Path("/tmp"), trip_days=6)
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 8),
            ),
            today=date(2026, 12, 16),
        )
        self.assertEqual(criteria.date_start, date(2026, 12, 17))
        self.assertEqual(criteria.date_end, date(2026, 12, 30))
        self.assertEqual(criteria.trip_days, 6)

    def test_repair_user_settings_returns_strictly_resolvable_baseline(
        self,
    ) -> None:
        today = date(2026, 12, 16)
        valid = UserSearchSettings(destination="KIX", trip_days=8)
        settings = make_settings(Path("/tmp"), trip_days=6)
        self.assertEqual(
            repair_user_settings(settings, valid, today=today), valid
        )

        conflict_origin = make_settings(
            Path("/tmp"), origin="KIX", destination="FUK", trip_days=6
        )
        repaired = repair_user_settings(
            conflict_origin,
            UserSearchSettings(destination="KIX"),
            today=today,
        )
        self.assertEqual(repaired.destination, None)
        self.assertEqual(
            resolve_criteria(
                conflict_origin, repaired, today=today
            ).destination,
            "FUK",
        )

        conflict_days = make_settings(Path("/tmp"), trip_days=10)
        repaired = repair_user_settings(
            conflict_days,
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
            today=today,
        )
        self.assertEqual(
            repaired,
            UserSearchSettings(
                destination="KIX",
                trip_days=7,
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 14),
            ),
        )
        criteria = resolve_criteria(
            conflict_days, repaired, today=today
        )
        self.assertEqual(criteria.trip_days, 7)


if __name__ == "__main__":
    unittest.main()
