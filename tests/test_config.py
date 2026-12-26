from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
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
    "origin": "TPE",
    "destination": "FUK",
    "state_file": "data/travelbot.sqlite3",
}
ENV = {"PUBLIC_BASE_URL": "https://line-settings.example.test"}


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
        self.assertNotIn("trip_days", raw)
        self.assertNotIn("schedule", raw)
        self.assertNotIn("daily_at", raw)
        self.assertNotIn("airlines", raw)
        settings = load_settings(ROOT / "config.example.json", environ=ENV)
        self.assertEqual(settings.origin, "TPE")
        self.assertEqual(settings.destination, "FUK")
        self.assertFalse(hasattr(settings, "trip_days"))
        self.assertFalse(hasattr(settings, "airlines"))
        self.assertEqual(settings.timezone, ZoneInfo("Asia/Taipei"))
        self.assertFalse(hasattr(settings, "daily_at"))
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

    def test_normalizes_airport_codes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = dict(BASE_CONFIG)
            config.update({"origin": " tpe ", "destination": "fuk"})
            settings = load_settings(write_config(root, config), environ=ENV)
            self.assertEqual(settings.origin, "TPE")
            self.assertEqual(settings.destination, "FUK")
            self.assertFalse(hasattr(settings, "airlines"))

    def test_missing_configuration_file_fails(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(Path("/nonexistent/config.json"), environ=ENV)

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
                "trip_days",
                "schedule",
                "daily_at",
            ):
                with self.subTest(legacy=legacy):
                    config = dict(BASE_CONFIG)
                    config[legacy] = [] if legacy == "monitors" else "2027-02-08"
                    with self.assertRaises(ConfigurationError) as raised:
                        load_settings(write_config(root, config), environ=ENV)
                    self.assertIn(legacy, str(raised.exception))
                    self.assertIn("round-trip date pair", str(raised.exception))
                    self.assertNotIn("airlines", str(raised.exception))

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
                            write_config(Path(temp_dir), config), environ=ENV
                        )

    def test_rejects_same_origin_and_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = dict(BASE_CONFIG)
            config["destination"] = "TPE"
            with self.assertRaises(ConfigurationError):
                load_settings(write_config(Path(temp_dir), config), environ=ENV)

    def test_accepts_override_daily_search_limit_and_defaults_to_ten(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = dict(BASE_CONFIG)
            self.assertNotIn("daily_search_limit", config)
            self.assertEqual(
                load_settings(write_config(root, config), environ=ENV).daily_search_limit,
                10,
            )
            config["daily_search_limit"] = 20
            self.assertEqual(
                load_settings(write_config(root, config), environ=ENV).daily_search_limit,
                20,
            )

    def test_ignores_legacy_airlines_key_with_any_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            baseline = load_settings(
                write_config(root, BASE_CONFIG), environ=ENV
            )
            for value in (
                [],
                ["C"],
                ["CAL"],
                ["C1X"],
                ["CI", 123],
                ["ci", "BR", "ci", "J9"],
                "CI",
                123,
                None,
            ):
                with self.subTest(value=value):
                    config = dict(BASE_CONFIG)
                    config["airlines"] = value
                    settings = load_settings(
                        write_config(root, config), environ=ENV
                    )
                    self.assertEqual(settings, baseline)
                    self.assertFalse(hasattr(settings, "airlines"))

    def test_rejects_removed_schedule_and_daily_at_config(self) -> None:
        for extra in (
            {"schedule": {"daily_at": "09:00"}},
            {"schedule": {}},
            {"daily_at": "09:00"},
        ):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as temp_dir:
                config = dict(BASE_CONFIG)
                config.update(extra)
                with self.assertRaises(ConfigurationError) as raised:
                    load_settings(
                        write_config(Path(temp_dir), config), environ=ENV
                    )
                message = str(raised.exception)
                self.assertIn("no longer supported", message)
                self.assertIn("settings web page", message)

    def test_daily_search_limit_defaults_to_ten_and_accepts_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = load_settings(write_config(root, BASE_CONFIG), environ=ENV)
            self.assertEqual(settings.daily_search_limit, 10)
            for value in (1, 1000):
                with self.subTest(value=value):
                    config = dict(BASE_CONFIG)
                    config["daily_search_limit"] = value
                    settings = load_settings(
                        write_config(root, config), environ=ENV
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
                            write_config(Path(temp_dir), config), environ=ENV
                        )

    def test_legacy_line_env_prefers_explicit_multi_user_env(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG),
                environ={
                    **ENV,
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
                        **ENV,
                        "LINE_ALLOWED_USER_IDS": "   ",
                        "LINE_ALLOWED_USER_ID": "U-allowed",
                        "LINE_USER_ID": "U-user",
                    },
                    ("U-allowed",),
                ),
                (
                    {
                        **ENV,
                        "LINE_ALLOWED_USER_IDS": "",
                        "LINE_USER_ID": "U-user",
                    },
                    ("U-user",),
                ),
                (ENV, ()),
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
                        **ENV,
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
            settings = load_settings(write_config(root, BASE_CONFIG), environ=ENV)
            self.assertEqual(settings.state_path, root / "data/travelbot.sqlite3")

    def test_telegram_settings_are_loaded_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG),
                environ={
                    **ENV,
                    "TELEGRAM_BOT_TOKEN": "123:token",
                    "TELEGRAM_ALLOWED_CHAT_IDS": " 111 , 222 , 111 , ",
                },
            )
            self.assertEqual(settings.telegram_bot_token, "123:token")
            self.assertEqual(settings.legacy_telegram_chat_ids, ("111", "222"))

    def test_telegram_settings_default_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG), environ=ENV
            )
            self.assertEqual(settings.telegram_bot_token, "")
            self.assertEqual(settings.legacy_telegram_chat_ids, ())

    def test_whitespace_telegram_token_is_treated_as_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = load_settings(
                write_config(Path(temp_dir), BASE_CONFIG),
                environ={**ENV, "TELEGRAM_BOT_TOKEN": "   "},
            )
            self.assertEqual(settings.telegram_bot_token, "")

    def test_public_base_url_is_required(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_config(Path(temp_dir), BASE_CONFIG)
            with self.assertRaises(ConfigurationError) as raised:
                load_settings(path, environ={})
            self.assertIn("PUBLIC_BASE_URL", str(raised.exception))

    def test_public_base_url_must_be_https_root_origin(self) -> None:
        invalid_values = (
            "",
            "   ",
            "http://example.test",
            "https://",
            "https://example.test/path",
            "https://example.test/?x=1",
            "https://example.test/#frag",
            "https://user:pass@example.test",
            "https://example.test:abc",
            "https://example.test:0",
            "https://example.test:99999",
            "https://example.test:",
            "https://example.test\\path",
            "not a url",
            "https://exa mple.test",
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    config = dict(BASE_CONFIG)
                    path = write_config(Path(temp_dir), config)
                    with self.assertRaises(ConfigurationError) as raised:
                        load_settings(
                            path,
                            environ={"PUBLIC_BASE_URL": value},
                        )
                    self.assertIn("PUBLIC_BASE_URL", str(raised.exception))

    def test_public_base_url_normalizes_trailing_slash_and_scheme(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_config(Path(temp_dir), BASE_CONFIG)
            settings = load_settings(
                path,
                environ={"PUBLIC_BASE_URL": " https://line.example.test/ "},
            )
            self.assertEqual(
                settings.public_base_url, "https://line.example.test"
            )
            settings = load_settings(
                path,
                environ={"PUBLIC_BASE_URL": "HTTPS://Line.Example.Test/"},
            )
            self.assertEqual(
                settings.public_base_url, "https://Line.Example.Test"
            )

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
                        write_config(root, config), environ=ENV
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
                        write_config(root, config), environ=ENV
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
                        load_settings(write_config(root, config), environ=ENV)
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
                                write_config(root, config), environ=ENV
                            )


if __name__ == "__main__":
    unittest.main()
