from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.config import (
    ConfigurationError,
    RateLimitSettings,
    load_settings,
)


ROOT = Path(__file__).resolve().parents[1]
BASE_CONFIG = {
    "timezone": "Asia/Taipei",
    "schedule": {"daily_at": "09:00"},
    "origin": "TPE",
    "destination": "FUK",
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
        raw = json.loads(
            (ROOT / "config.example.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("date_start", raw)
        self.assertNotIn("date_end", raw)
        settings = load_settings(ROOT / "config.example.json", environ={})
        self.assertEqual(settings.origin, "TPE")
        self.assertEqual(settings.destination, "FUK")
        self.assertEqual(settings.trip_days, 6)
        self.assertEqual(
            settings.airlines, ("CI", "BR", "JL", "CX", "JX", "IT")
        )
        self.assertEqual(settings.timezone, ZoneInfo("Asia/Taipei"))
        self.assertEqual(settings.daily_at, time(9, 0))
        self.assertEqual(settings.daily_search_limit, 10)
        self.assertEqual(settings.rate_limit, RateLimitSettings(10, 60))
        self.assertEqual(raw["rate_limit"]["max_queries"], 10)
        self.assertEqual(raw["rate_limit"]["window_minutes"], 60)
        self.assertEqual(settings.legacy_line_user_ids, ())
        self.assertEqual(
            settings.state_path, ROOT / "data/travelbot.sqlite3"
        )
        self.assertFalse(hasattr(settings, "destinations"))
        self.assertFalse(hasattr(settings, "search_days"))
        self.assertFalse(hasattr(settings, "date_start"))
        self.assertFalse(hasattr(settings, "date_end"))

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
                "date_start",
                "date_end",
            ):
                with self.subTest(legacy=legacy):
                    config = dict(BASE_CONFIG)
                    config[legacy] = [] if legacy == "monitors" else "2027-02-08"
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

    def test_accepts_override_daily_search_limit_and_defaults_to_ten(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = dict(BASE_CONFIG)
            self.assertNotIn("daily_search_limit", config)
            self.assertEqual(
                load_settings(write_config(root, config), environ={}).daily_search_limit,
                10,
            )
            config["daily_search_limit"] = 20
            self.assertEqual(
                load_settings(write_config(root, config), environ={}).daily_search_limit,
                20,
            )

    def test_rejects_invalid_trip_days(self) -> None:
        for value in (1, 15, 60, 0, -1, "6", True, 6.0):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config["trip_days"] = value
                    with self.assertRaises(ConfigurationError):
                        load_settings(
                            write_config(Path(temp_dir), config), environ={}
                        )

    def test_accepts_trip_days_boundaries(self) -> None:
        for value in (2, 14):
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

    def test_daily_search_limit_defaults_to_ten_and_accepts_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = load_settings(write_config(root, BASE_CONFIG), environ={})
            self.assertEqual(settings.daily_search_limit, 10)
            for value in (1, 1000):
                with self.subTest(value=value):
                    config = dict(BASE_CONFIG)
                    config["daily_search_limit"] = value
                    settings = load_settings(
                        write_config(root, config), environ={}
                    )
                    self.assertEqual(settings.daily_search_limit, value)

    def test_daily_search_limit_rejects_invalid_values(self) -> None:
        for value in (0, -1, 1001, True, 1.5, "10", None):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    config["daily_search_limit"] = value
                    with self.assertRaises(ConfigurationError):
                        load_settings(
                            write_config(Path(temp_dir), config), environ={}
                        )

    def test_legacy_line_env_prefers_explicit_multi_user_env(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG),
                environ={
                    "LINE_ALLOWED_USER_IDS": " U-a , U-b , U-a , ",
                    "LINE_ALLOWED_USER_ID": "U-legacy",
                    "LINE_USER_ID": "U-legacy",
                },
            )
            self.assertEqual(settings.legacy_line_user_ids, ("U-a", "U-b"))

    def test_legacy_line_blank_explicit_env_falls_back_to_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_config(Path(temp_dir), BASE_CONFIG)
            for env, expected in (
                (
                    {
                        "LINE_ALLOWED_USER_IDS": "   ",
                        "LINE_ALLOWED_USER_ID": "U-allowed",
                        "LINE_USER_ID": "U-user",
                    },
                    ("U-allowed",),
                ),
                (
                    {
                        "LINE_ALLOWED_USER_IDS": "",
                        "LINE_USER_ID": "U-user",
                    },
                    ("U-user",),
                ),
                ({}, ()),
            ):
                with self.subTest(env=env):
                    settings = load_settings(path, environ=env)
                    self.assertEqual(settings.legacy_line_user_ids, expected)

    def test_different_legacy_line_env_values_prefers_explicit(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_config(Path(temp_dir), BASE_CONFIG)
            with self.assertLogs("travelbot.config", level="WARNING") as logs:
                settings = load_settings(
                    path,
                    environ={
                        "LINE_ALLOWED_USER_ID": "U-allowed",
                        "LINE_USER_ID": "U-push",
                    },
                )
            self.assertEqual(settings.legacy_line_user_ids, ("U-allowed",))
            self.assertTrue(
                any("differ" in line for line in logs.output)
            )

    def test_state_file_is_relative_to_config_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = load_settings(write_config(root, BASE_CONFIG), environ={})
            self.assertEqual(settings.state_path, root / "data/travelbot.sqlite3")

    def test_telegram_settings_are_loaded_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG),
                environ={
                    "TELEGRAM_BOT_TOKEN": "123:token",
                    "TELEGRAM_ALLOWED_CHAT_IDS": " 111 , 222 , 111 , ",
                },
            )
            self.assertEqual(settings.telegram_bot_token, "123:token")
            self.assertEqual(settings.legacy_telegram_chat_ids, ("111", "222"))

    def test_telegram_settings_default_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG), environ={}
            )
            self.assertEqual(settings.telegram_bot_token, "")
            self.assertEqual(settings.legacy_telegram_chat_ids, ())

    def test_whitespace_telegram_token_is_treated_as_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG),
                environ={"TELEGRAM_BOT_TOKEN": "   "},
            )
            self.assertEqual(settings.telegram_bot_token, "")

    def test_rate_limit_defaults_when_omitted_or_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for config in (
                BASE_CONFIG,
                {**BASE_CONFIG, "rate_limit": {}},
                {**BASE_CONFIG, "rate_limit": {"max_queries": 3}},
                {**BASE_CONFIG, "rate_limit": {"window_minutes": 15}},
            ):
                with self.subTest(config=config):
                    settings = load_settings(
                        write_config(root, config), environ={}
                    )
                    if config.get("rate_limit", {}).get("max_queries") == 3:
                        expected = RateLimitSettings(3, 60)
                    elif config.get("rate_limit", {}).get("window_minutes") == 15:
                        expected = RateLimitSettings(10, 15)
                    else:
                        expected = RateLimitSettings(10, 60)
                    self.assertEqual(settings.rate_limit, expected)

    def test_rate_limit_accepts_bounds_and_custom_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for payload, expected in (
                ({"max_queries": 1, "window_minutes": 1}, RateLimitSettings(1, 1)),
                (
                    {"max_queries": 1000, "window_minutes": 1440},
                    RateLimitSettings(1000, 1440),
                ),
                (
                    {"max_queries": 25, "window_minutes": 120},
                    RateLimitSettings(25, 120),
                ),
            ):
                with self.subTest(payload=payload):
                    config = {**BASE_CONFIG, "rate_limit": payload}
                    settings = load_settings(
                        write_config(root, config), environ={}
                    )
                    self.assertEqual(settings.rate_limit, expected)

    def test_rate_limit_rejects_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            invalid_objects = (None, [], "10", 10, True)
            for value in invalid_objects:
                with self.subTest(value=value):
                    config = {**BASE_CONFIG, "rate_limit": value}
                    with self.assertRaises(ConfigurationError):
                        load_settings(write_config(root, config), environ={})
            for field, values in (
                ("max_queries", (0, -1, 1001, True, 1.5, "10", None)),
                ("window_minutes", (0, -1, 1441, True, 1.5, "60", None)),
            ):
                for value in values:
                    with self.subTest(field=field, value=value):
                        config = {
                            **BASE_CONFIG,
                            "rate_limit": {field: value},
                        }
                        with self.assertRaises(ConfigurationError):
                            load_settings(
                                write_config(root, config), environ={}
                            )


if __name__ == "__main__":
    unittest.main()
