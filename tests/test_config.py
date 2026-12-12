from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travelbot.config import ConfigurationError, load_settings


ROOT = Path(__file__).resolve().parents[1]


def write_config(root: Path, config: dict) -> Path:
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "destinations.json").write_text(
        json.dumps([{"id": "tokyo", "name": "東京", "airports": ["NRT"]}]),
        encoding="utf-8",
    )
    path = root / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


class SettingsTests(unittest.TestCase):
    def test_loads_full_destination_list_with_defaults(self) -> None:
        settings = load_settings(ROOT / "config.example.json", environ={})
        self.assertEqual(len(settings.destinations), 11)
        expected_airports = {
            "tokyo": ("NRT", "HND"),
            "osaka": ("KIX",),
            "fukuoka": ("FUK",),
            "okinawa": ("OKA",),
            "busan": ("PUS",),
            "bangkok": ("BKK", "DMK"),
            "chiang-mai": ("CNX",),
            "shanghai": ("PVG", "SHA"),
            "shenzhen": ("SZX",),
            "chongqing": ("CKG",),
            "hong-kong": ("HKG",),
        }
        self.assertEqual(
            {key: value.airports for key, value in settings.destinations.items()},
            expected_airports,
        )
        self.assertEqual(settings.origin_airports, ("TPE", "TSA"))
        self.assertEqual(settings.default_trip_days, 5)
        # No monitor machinery and no price cap exist anywhere in settings.
        self.assertFalse(hasattr(settings, "monitors"))
        self.assertFalse(hasattr(settings, "search_window_days"))

    def test_search_days_default_to_90_and_follow_the_environment(self) -> None:
        settings = load_settings(ROOT / "config.example.json", environ={})
        self.assertEqual(settings.search_days, 90)
        custom = load_settings(
            ROOT / "config.example.json",
            environ={"TRAVEL_BOT_SEARCH_DAYS": "120"},
        )
        self.assertEqual(custom.search_days, 120)

    def test_search_days_rejects_non_integer_or_out_of_range_values(self) -> None:
        for value in ("abc", "0", "-5", "367", "1.5", ""):
            with self.subTest(value=value):
                with self.assertRaises(ConfigurationError):
                    load_settings(
                        ROOT / "config.example.json",
                        environ={"TRAVEL_BOT_SEARCH_DAYS": value},
                    )

    def test_removed_config_keys_fail_fast_with_removal_instructions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for legacy in ("monitors", "search_window_days"):
                with self.subTest(legacy=legacy):
                    path = write_config(root, {legacy: [] if legacy == "monitors" else 90})
                    with self.assertRaises(ConfigurationError) as raised:
                        load_settings(path, environ={})
                    self.assertIn(legacy, str(raised.exception))
                    self.assertIn("TRAVEL_BOT_SEARCH_DAYS", str(raised.exception))

    def test_rejects_duplicate_destination_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "data").mkdir()
            (root / "data" / "destinations.json").write_text(
                json.dumps(
                    [
                        {"id": "tokyo", "name": "東京", "airports": ["NRT"]},
                        {"id": "tokyo", "name": "東京二號", "airports": ["HND"]},
                    ]
                ),
                encoding="utf-8",
            )
            path = root / "config.json"
            path.write_text(
                json.dumps({"destinations_file": "data/destinations.json"}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigurationError):
                load_settings(path, environ={})

    def test_rejects_airport_listed_under_two_destinations(self) -> None:
        # Two destinations sharing an airport would make one of them own
        # every offer and the other never receive a message.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "data").mkdir()
            (root / "data" / "destinations.json").write_text(
                json.dumps(
                    [
                        {"id": "osaka", "name": "大阪", "airports": ["KIX"]},
                        {"id": "kansai", "name": "關西", "airports": ["KIX", "UKB"]},
                    ]
                ),
                encoding="utf-8",
            )
            path = root / "config.json"
            path.write_text(
                json.dumps({"destinations_file": "data/destinations.json"}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigurationError) as raised:
                load_settings(path, environ={})
            self.assertIn("KIX", str(raised.exception))
            self.assertIn("osaka", str(raised.exception))
            self.assertIn("kansai", str(raised.exception))

    def test_rejects_empty_destination_list(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "data").mkdir()
            (root / "data" / "destinations.json").write_text("[]", encoding="utf-8")
            path = root / "config.json"
            path.write_text(
                json.dumps({"destinations_file": "data/destinations.json"}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigurationError):
                load_settings(path, environ={})

    def test_rejects_timezone_offset_in_daily_clock_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = write_config(
                root,
                {"destinations_file": "data/destinations.json", "schedule": {"daily_at": "09:00+08:00"}},
            )
            with self.assertRaises(ConfigurationError):
                load_settings(path, environ={})


if __name__ == "__main__":
    unittest.main()
