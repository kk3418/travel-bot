from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.config import ConfigurationError, load_settings


ROOT = Path(__file__).resolve().parents[1]
BASE_CONFIG = {
    "timezone": "Asia/Taipei",
    "schedule": {"daily_at": "09:00"},
    "origin": "TPE",
    "destination": "FUK",
    "date_start": "2027-02-08",
    "date_end": "2027-02-22",
    "trip_days": 6,
    "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
    "state_file": "data/travelbot.sqlite3",
}


def write_config(root: Path, config: dict) -> Path:
    path = root / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


class SettingsTests(unittest.TestCase):
    def test_loads_example_single_route_config(self) -> None:
        settings = load_settings(ROOT / "config.example.json", environ={})
        self.assertEqual(settings.origin, "TPE")
        self.assertEqual(settings.destination, "FUK")
        self.assertEqual(settings.date_start, date(2027, 2, 8))
        self.assertEqual(settings.date_end, date(2027, 2, 22))
        self.assertEqual(settings.trip_days, 6)
        self.assertEqual(
            settings.airlines, ("CI", "BR", "JL", "CX", "JX", "IT")
        )
        self.assertEqual(settings.timezone, ZoneInfo("Asia/Taipei"))
        self.assertEqual(settings.daily_at, time(9, 0))
        self.assertEqual(
            settings.state_path, ROOT / "data/travelbot.sqlite3"
        )
        self.assertFalse(hasattr(settings, "destinations"))
        self.assertFalse(hasattr(settings, "search_days"))

    def test_normalizes_airport_and_airline_codes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = dict(BASE_CONFIG)
            config.update(
                {
                    "origin": " tpe ",
                    "destination": "fuk",
                    "airlines": ["ci", "BR", "ci", "J9"],
                }
            )
            settings = load_settings(write_config(root, config), environ={})
            self.assertEqual(settings.origin, "TPE")
            self.assertEqual(settings.destination, "FUK")
            self.assertEqual(settings.airlines, ("CI", "BR", "J9"))

    def test_missing_configuration_file_fails(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(Path("/nonexistent/config.json"), environ={})

    def test_removed_config_keys_fail_fast_with_removal_instructions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for legacy in (
                "destinations_file",
                "origin_airports",
                "default_trip_days",
                "exchange_rates_to_twd",
                "search_window_days",
                "monitors",
            ):
                with self.subTest(legacy=legacy):
                    config = dict(BASE_CONFIG)
                    config[legacy] = [] if legacy == "monitors" else 1
                    with self.assertRaises(ConfigurationError) as raised:
                        load_settings(write_config(root, config), environ={})
                    self.assertIn(legacy, str(raised.exception))
                    self.assertIn("single route", str(raised.exception))

    def test_rejects_invalid_airports(self) -> None:
        cases = (
            ("origin", "TP"),
            ("origin", "TP1"),
            ("destination", ""),
            ("destination", "FUKK"),
            ("destination", 123),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config[field] = value
                    with self.assertRaises(ConfigurationError):
                        load_settings(
                            write_config(Path(temp_dir), config), environ={}
                        )

    def test_rejects_same_origin_and_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = dict(BASE_CONFIG)
            config["destination"] = "TPE"
            with self.assertRaises(ConfigurationError):
                load_settings(write_config(Path(temp_dir), config), environ={})

    def test_rejects_invalid_date_ranges(self) -> None:
        cases = (
            {"date_start": "2027-02-23", "date_end": "2027-02-22"},
            {"date_start": "2027-02-08", "date_end": "2027-03-11"},
            {"date_start": "not-a-date"},
            {"date_end": "2027/02/22"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config.update(overrides)
                    with self.assertRaises(ConfigurationError):
                        load_settings(
                            write_config(Path(temp_dir), config), environ={}
                        )

    def test_accepts_31_day_inclusive_range(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = dict(BASE_CONFIG)
            config.update({"date_start": "2027-02-01", "date_end": "2027-03-03"})
            settings = load_settings(write_config(Path(temp_dir), config), environ={})
            self.assertEqual((settings.date_end - settings.date_start).days + 1, 31)

    def test_rejects_invalid_trip_days(self) -> None:
        for value in (1, 61, 0, -1, "6", True, 6.0):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config["trip_days"] = value
                    with self.assertRaises(ConfigurationError):
                        load_settings(
                            write_config(Path(temp_dir), config), environ={}
                        )

    def test_accepts_trip_days_boundaries(self) -> None:
        for value in (2, 60):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config["trip_days"] = value
                    settings = load_settings(
                        write_config(Path(temp_dir), config), environ={}
                    )
                    self.assertEqual(settings.trip_days, value)

    def test_rejects_invalid_airlines(self) -> None:
        for value in ([], ["C"], ["CAL"], ["C1X"], ["CI", 123], "CI"):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config["airlines"] = value
                    with self.assertRaises(ConfigurationError):
                        load_settings(
                            write_config(Path(temp_dir), config), environ={}
                        )

    def test_rejects_timezone_offset_in_daily_clock_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = dict(BASE_CONFIG)
            config["schedule"] = {"daily_at": "09:00+08:00"}
            with self.assertRaises(ConfigurationError):
                load_settings(write_config(Path(temp_dir), config), environ={})

    def test_state_file_is_relative_to_config_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = load_settings(write_config(root, BASE_CONFIG), environ={})
            self.assertEqual(settings.state_path, root / "data/travelbot.sqlite3")


if __name__ == "__main__":
    unittest.main()
