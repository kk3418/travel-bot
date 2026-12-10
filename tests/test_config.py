from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travelbot.config import ConfigurationError, load_settings


ROOT = Path(__file__).resolve().parents[1]


class SettingsTests(unittest.TestCase):
    def test_loads_initial_destination_list_and_monitor(self) -> None:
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
        self.assertEqual(settings.monitors[0].trip_days, 5)

    def test_rejects_unknown_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "data").mkdir()
            (root / "data" / "destinations.json").write_text(
                json.dumps(
                    [{"id": "tokyo", "name": "東京", "airports": ["NRT"]}]
                ),
                encoding="utf-8",
            )
            config = {
                "destinations_file": "data/destinations.json",
                "monitors": [
                    {
                        "id": "bad",
                        "enabled": True,
                        "destination": "missing",
                        "max_price_twd": 12000,
                        "trip_days": 5,
                        "date_range": None,
                    }
                ],
            }
            path = root / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                load_settings(path, environ={})

    def test_rejects_invalid_date_range(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "data").mkdir()
            (root / "data" / "destinations.json").write_text(
                json.dumps(
                    [{"id": "tokyo", "name": "東京", "airports": ["NRT"]}]
                ),
                encoding="utf-8",
            )
            config = {
                "destinations_file": "data/destinations.json",
                "monitors": [
                    {
                        "id": "tokyo",
                        "enabled": True,
                        "destination": "tokyo",
                        "max_price_twd": 12000,
                        "trip_days": 5,
                        "date_range": {
                            "start": "2027-02-01",
                            "end": "2027-01-01",
                        },
                    }
                ],
            }
            path = root / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                load_settings(path, environ={})

    def test_rejects_timezone_offset_in_daily_clock_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "data").mkdir()
            (root / "data" / "destinations.json").write_text(
                json.dumps([{"id": "tokyo", "name": "東京", "airports": ["NRT"]}]),
                encoding="utf-8",
            )
            config = {
                "destinations_file": "data/destinations.json",
                "schedule": {"daily_at": "09:00+08:00"},
                "monitors": [
                    {
                        "id": "tokyo",
                        "enabled": True,
                        "destination": "tokyo",
                        "max_price_twd": 12000,
                        "trip_days": 5,
                        "date_range": None,
                    }
                ],
            }
            path = root / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                load_settings(path, environ={})
