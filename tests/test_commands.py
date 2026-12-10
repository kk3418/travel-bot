from __future__ import annotations

import unittest

from travelbot.commands import CommandError, parse_immediate_command


class ImmediateCommandTests(unittest.TestCase):
    def test_explicit_and_default_days(self) -> None:
        self.assertEqual(parse_immediate_command("立即查詢 7", 5), 7)
        self.assertEqual(parse_immediate_command("立即查詢", 5), 5)
        self.assertIsNone(parse_immediate_command("你好", 5))

    def test_rejects_bad_days(self) -> None:
        for text in (
            "立即查詢 0",
            "立即查詢 61",
            "立即查詢 abc",
            "立即查詢 5 天",
            "立即查詢 ²",
            f"立即查詢 {'9' * 5000}",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError):
                    parse_immediate_command(text, 5)
