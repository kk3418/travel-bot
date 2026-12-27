from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path

from tests.helpers import make_settings
from travelbot.criteria import (
    SearchValidationError,
    default_criteria,
    default_date_range,
    normalize_airline_code,
    normalize_airlines,
    normalize_destination,
    normalize_max_stops,
    normalize_push_result_limit,
    normalize_stored_overrides,
    parse_airlines_value,
    parse_date_value,
    parse_max_stops_value,
    recover_effective_criteria,
    resolve_criteria,
    shift_expired_date_range,
    validate_criteria,
)
from travelbot.models import SearchCriteria, UserSearchSettings


class DefaultDateRangeTests(unittest.TestCase):
    def test_AC1_default_range_is_tomorrow_plus_seven_days(self) -> None:
        self.assertEqual(
            default_date_range(date(2026, 12, 21)),
            (date(2026, 12, 22), date(2026, 12, 29)),
        )
        self.assertEqual(
            default_date_range(date(2026, 12, 14)),
            (date(2026, 12, 15), date(2026, 12, 22)),
        )
        start, end = default_date_range(date(2026, 12, 21))
        self.assertEqual((end - start).days + 1, 8)

    def test_AC2_month_end_year_end_and_leap_day_boundaries(self) -> None:
        cases = (
            (date(2027, 1, 31), date(2027, 2, 1), date(2027, 2, 8)),
            (date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 8)),
            (date(2027, 2, 28), date(2027, 3, 1), date(2027, 3, 8)),
            (date(2028, 2, 28), date(2028, 2, 29), date(2028, 3, 7)),
            (date(2028, 2, 29), date(2028, 3, 1), date(2028, 3, 8)),
        )
        for today, expected_start, expected_end in cases:
            with self.subTest(today=today):
                self.assertEqual(
                    default_date_range(today),
                    (expected_start, expected_end),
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

    def test_airline_normalization_and_api_list_parsing(self) -> None:
        self.assertEqual(normalize_airline_code(" ci "), "CI")
        self.assertEqual(normalize_airline_code("9c"), "9C")
        self.assertEqual(
            normalize_airlines(("ci", "BR", "CI")), ("BR", "CI")
        )
        self.assertEqual(parse_airlines_value("ci, BR,jl"), ("BR", "CI", "JL"))
        for value in ("", "  ", "C", "CAL", "CI,,BR", "C1X", "１２"):
            with self.subTest(value=value):
                with self.assertRaises(SearchValidationError) as raised:
                    parse_airlines_value(value)
                self.assertEqual(raised.exception.field, "airlines")
        with self.assertRaises(SearchValidationError) as raised:
            normalize_airlines(())
        self.assertEqual(raised.exception.field, "airlines")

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
    def test_accepts_same_day_long_range_and_airlines(self) -> None:
        validate_criteria(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 1, 1),
                date_end=date(2027, 3, 1),
                airlines=("BR", "CI"),
            ),
            today=date(2026, 12, 21),
        )
        validate_criteria(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 8),
                airlines=("CI",),
            ),
            today=date(2026, 12, 21),
        )
        validate_criteria(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 8),
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 8),
            ).airlines,
            (),
        )

    def test_rejects_reversed_past_and_invalid_airlines(self) -> None:
        cases = (
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 9), date(2027, 2, 8), ("CI",)
                ),
                None,
                "date_start",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2026, 12, 20), date(2026, 12, 27), ("CI",)
                ),
                date(2026, 12, 21),
                "date_start",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 8), date(2027, 2, 13), ("CAL",)
                ),
                None,
                "airlines",
            ),
            (
                SearchCriteria(
                    "TPE", "FUK", date(2027, 2, 8), date(2027, 2, 13), "CI"  # type: ignore[arg-type]
                ),
                None,
                "airlines",
            ),
            (
                SearchCriteria(
                    "TPE", "TPE", date(2027, 2, 8), date(2027, 2, 13), ("CI",)
                ),
                None,
                "destination",
            ),
        )
        for criteria, today, field in cases:
            with self.subTest(criteria=criteria):
                with self.assertRaises(SearchValidationError) as raised:
                    validate_criteria(criteria, today=today)
                self.assertEqual(raised.exception.field, field)


class ResolveCriteriaTests(unittest.TestCase):
    def test_resolves_config_defaults_and_dynamic_dates(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = default_criteria(
            settings, today=date(2026, 12, 21)
        )
        self.assertEqual(criteria.origin, "TPE")
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.date_start, date(2026, 12, 22))
        self.assertEqual(criteria.date_end, date(2026, 12, 29))
        self.assertEqual(criteria.airlines, ())

    def test_applies_per_field_overrides_and_canonical_airlines(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = resolve_criteria(
            settings,
            UserSearchSettings(
                destination="kix",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 5, 1),
                airlines=("jl", "CI", "jl"),
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.destination, "KIX")
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 5, 1))
        self.assertEqual(criteria.airlines, ("CI", "JL"))

    def test_unset_date_override_uses_dynamic_default_not_partial_pair(
        self,
    ) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = resolve_criteria(
            settings,
            UserSearchSettings(destination="KIX", date_start=date(2027, 2, 8)),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.destination, "KIX")
        self.assertEqual(criteria.date_start, date(2026, 12, 22))
        self.assertEqual(criteria.date_end, date(2026, 12, 29))

    def test_rejects_past_date_on_resolution(self) -> None:
        settings = make_settings(Path("/tmp"))
        with self.assertRaises(SearchValidationError) as raised:
            resolve_criteria(
                settings,
                UserSearchSettings(
                    date_start=date(2026, 12, 20),
                    date_end=date(2026, 12, 27),
                ),
                today=date(2026, 12, 21),
            )
        self.assertEqual(raised.exception.field, "date_start")

    def test_resolution_treats_only_none_airlines_as_unrestricted(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = resolve_criteria(
            settings,
            UserSearchSettings(airlines=None),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.airlines, ())
        for empty in ([], ()):
            with self.subTest(empty=empty):
                with self.assertRaises(SearchValidationError) as raised:
                    resolve_criteria(
                        settings,
                        UserSearchSettings(
                            airlines=empty,  # type: ignore[arg-type]
                        ),
                        today=date(2026, 12, 21),
                    )
                self.assertEqual(raised.exception.field, "airlines")


class ExpiredDateShiftingTests(unittest.TestCase):
    def test_AC19_expired_dates_shift_to_tomorrow_preserving_days(self) -> None:
        self.assertEqual(
            shift_expired_date_range(
                date(2026, 11, 20),
                date(2026, 11, 25),
                today=date(2026, 12, 21),
            ),
            (date(2026, 12, 22), date(2026, 12, 27)),
        )
        normalized, changed = normalize_stored_overrides(
            UserSearchSettings(
                destination="KIX",
                date_start=date(2026, 11, 20),
                date_end=date(2026, 11, 25),
            ),
            today=date(2026, 12, 21),
        )
        self.assertTrue(changed)
        self.assertEqual(normalized.date_start, date(2026, 12, 22))
        self.assertEqual(normalized.date_end, date(2026, 12, 27))
        self.assertEqual(normalized.destination, "KIX")

    def test_today_and_future_ranges_are_not_shifted(self) -> None:
        for start, end in (
            (date(2026, 12, 21), date(2026, 12, 28)),
            (date(2027, 2, 8), date(2027, 4, 1)),
        ):
            normalized, changed = normalize_stored_overrides(
                UserSearchSettings(date_start=start, date_end=end),
                today=date(2026, 12, 21),
            )
            self.assertFalse(changed)
            self.assertEqual(normalized.date_start, start)
            self.assertEqual(normalized.date_end, end)

    def test_overflowing_shift_falls_back_to_no_dates(self) -> None:
        self.assertEqual(
            shift_expired_date_range(
                date(2026, 12, 1),
                date(9999, 12, 31),
                today=date(2026, 12, 21),
            ),
            (None, None),
        )
        normalized, changed = normalize_stored_overrides(
            UserSearchSettings(
                date_start=date(2026, 12, 1),
                date_end=date(9999, 12, 31),
            ),
            today=date(2026, 12, 21),
        )
        self.assertTrue(changed)
        self.assertIsNone(normalized.date_start)
        self.assertIsNone(normalized.date_end)


class RecoveryCriteriaTests(unittest.TestCase):
    def test_drops_destination_override_conflicting_with_new_origin(self) -> None:
        settings = make_settings(
            Path("/tmp"), origin="KIX", destination="FUK"
        )
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(destination="KIX"),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.destination, "FUK")
        self.assertEqual(criteria.date_start, date(2026, 12, 22))
        self.assertEqual(criteria.date_end, date(2026, 12, 29))

    def test_invalid_airline_override_falls_back_to_unrestricted(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 15),
                airlines=("BAD",),  # type: ignore[arg-type]
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.airlines, ())
        normalized, changed = normalize_stored_overrides(
            UserSearchSettings(airlines=("BAD",)),  # type: ignore[arg-type]
            today=date(2026, 12, 21),
        )
        self.assertTrue(changed)
        self.assertIsNone(normalized.airlines)

    def test_preserves_long_explicit_dates_and_valid_airlines(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 4, 14),
                airlines=("JL", "CI"),
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.destination, "KIX")
        self.assertEqual(criteria.date_start, date(2027, 2, 8))
        self.assertEqual(criteria.date_end, date(2027, 4, 14))
        self.assertEqual(criteria.airlines, ("CI", "JL"))

    def test_expired_stored_dates_shift_in_recovery(self) -> None:
        settings = make_settings(Path("/tmp"))
        criteria = recover_effective_criteria(
            settings,
            UserSearchSettings(
                date_start=date(2026, 11, 20),
                date_end=date(2026, 11, 25),
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(criteria.date_start, date(2026, 12, 22))
        self.assertEqual(criteria.date_end, date(2026, 12, 27))

    def test_same_day_and_invalid_dates(self) -> None:
        settings = make_settings(Path("/tmp"))
        same_day = recover_effective_criteria(
            settings,
            UserSearchSettings(
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 8),
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(same_day.date_start, date(2027, 2, 8))
        self.assertEqual(same_day.date_end, date(2027, 2, 8))
        invalid = recover_effective_criteria(
            settings,
            UserSearchSettings(
                date_start=date(2027, 2, 9),
                date_end=date(2027, 2, 8),
            ),
            today=date(2026, 12, 21),
        )
        self.assertEqual(invalid.date_start, date(2026, 12, 22))
        self.assertEqual(invalid.date_end, date(2026, 12, 29))


class PushResultLimitTests(unittest.TestCase):
    def test_AC2_AC5_normalize_push_result_limit(self) -> None:
        for value in (5, 10, 15, 20, 25):
            self.assertEqual(normalize_push_result_limit(value), value)
        for value in (0, 1, 26, -5, True, False, 5.0, "5", None, [], {}):
            with self.subTest(value=value):
                with self.assertRaises(SearchValidationError) as raised:
                    normalize_push_result_limit(value)
                self.assertEqual(raised.exception.field, "result_limit")


class MaxStopsTests(unittest.TestCase):
    def test_AC3_normalize_and_parse_max_stops_boundaries(self) -> None:
        self.assertIsNone(normalize_max_stops(None))
        for value in (0, 1, 2):
            self.assertEqual(normalize_max_stops(value), value)
        for value in (True, False, 3, -1, 1.0, "0", "1", [], {}):
            with self.subTest(value=value):
                with self.assertRaises(SearchValidationError) as raised:
                    normalize_max_stops(value)
                self.assertEqual(raised.exception.field, "max_stops")

        self.assertIsNone(parse_max_stops_value(None))
        self.assertIsNone(parse_max_stops_value(""))
        self.assertIsNone(parse_max_stops_value("   "))
        self.assertEqual(parse_max_stops_value("0"), 0)
        self.assertEqual(parse_max_stops_value(" 1 "), 1)
        self.assertEqual(parse_max_stops_value("2"), 2)
        for value in ("3", "-1", "01", "+1", "1.0", "abc", 0, True):
            with self.subTest(value=value):
                with self.assertRaises(SearchValidationError) as raised:
                    parse_max_stops_value(value)
                self.assertEqual(raised.exception.field, "max_stops")

    def test_AC2_AC3_criteria_validation_rejects_invalid_max_stops(self) -> None:
        criteria = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            max_stops=3,
        )
        with self.assertRaises(SearchValidationError) as raised:
            validate_criteria(criteria, today=date(2026, 12, 21))
        self.assertEqual(raised.exception.field, "max_stops")
        self.assertEqual(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ).max_stops,
            None,
        )

    def test_AC2_AC3_resolve_preserves_or_defaults_max_stops(self) -> None:
        settings = make_settings(Path("/tmp"))
        for value in (None, 0, 1, 2):
            criteria = resolve_criteria(
                settings,
                UserSearchSettings(max_stops=value),
                today=date(2026, 12, 21),
            )
            self.assertEqual(criteria.max_stops, value)
            self.assertIn(value, criteria.as_key())

    def test_AC5_stored_override_normalization_and_recovery(self) -> None:
        valid = UserSearchSettings(
            destination="KIX", max_stops=2
        )
        normalized, changed = normalize_stored_overrides(
            valid, today=date(2026, 12, 21)
        )
        self.assertFalse(changed)
        self.assertEqual(normalized.max_stops, 2)
        settings = make_settings(Path("/tmp"))
        recovered = recover_effective_criteria(
            settings, valid, today=date(2026, 12, 21)
        )
        self.assertEqual(recovered.max_stops, 2)
        # Invalid stored value (e.g. legacy/corrupted row) degrades to None.
        invalid = UserSearchSettings(max_stops=3)  # type: ignore[arg-type]
        normalized, changed = normalize_stored_overrides(
            invalid, today=date(2026, 12, 21)
        )
        self.assertTrue(changed)
        self.assertIsNone(normalized.max_stops)
        recovered = recover_effective_criteria(
            settings, invalid, today=date(2026, 12, 21)
        )
        self.assertIsNone(recovered.max_stops)
        with self.assertRaises(SearchValidationError):
            resolve_criteria(settings, invalid, today=date(2026, 12, 21))


if __name__ == "__main__":
    unittest.main()
