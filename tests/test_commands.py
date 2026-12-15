from __future__ import annotations

import unittest

from travelbot.commands import (
    INVALID_TRIP_DAYS_MESSAGE,
    RESET_TRIP_DAYS_USAGE_MESSAGE,
    UNSUPPORTED_ARGUMENT_MESSAGE,
    CommandError,
    parse_immediate_command,
    parse_trip_days_command,
)


class ImmediateCommandTests(unittest.TestCase):
    def test_exact_command_is_recognized_and_other_text_is_ignored(self) -> None:
        # AC-8: the query conditions are fixed now, so the command takes no
        # arguments.
        self.assertTrue(parse_immediate_command("立即查詢"))
        self.assertTrue(parse_immediate_command("  立即查詢  "))
        self.assertIsNone(parse_immediate_command("你好"))
        self.assertIsNone(parse_immediate_command("立即查詢嗎"))

    def test_any_argument_is_rejected_with_the_retirement_notice(self) -> None:
        for text in (
            "立即查詢 5",
            "立即查詢 0",
            "立即查詢 abc",
            "立即查詢 5 天",
            f"立即查詢 {'9' * 5000}",
        ):
            with self.subTest(text=text[:30]):
                with self.assertRaises(CommandError) as raised:
                    parse_immediate_command(text)
                self.assertEqual(str(raised.exception), UNSUPPORTED_ARGUMENT_MESSAGE)


class TripDaysCommandTests(unittest.TestCase):
    def test_parses_set_get_and_reset_commands(self) -> None:
        self.assertEqual(parse_trip_days_command("天數 8"), ("set_trip_days", 8))
        self.assertEqual(parse_trip_days_command("  天數   2  "), ("set_trip_days", 2))
        self.assertEqual(parse_trip_days_command("天數 60"), ("set_trip_days", 60))
        self.assertEqual(parse_trip_days_command("天數"), ("get_trip_days", None))
        self.assertEqual(parse_trip_days_command("  天數  "), ("get_trip_days", None))
        self.assertEqual(
            parse_trip_days_command("重設天數"), ("reset_trip_days", None)
        )

    def test_unrelated_text_is_not_a_trip_days_command(self) -> None:
        for text in ("", "   ", "你好", "天數8", "重設天數8", "立即查詢"):
            with self.subTest(text=text):
                self.assertIsNone(parse_trip_days_command(text))

    def test_rejects_invalid_trip_days_arguments(self) -> None:
        for text in (
            "天數 1",
            "天數 61",
            "天數 0",
            "天數 abc",
            "天數 8.0",
            "天數 +8",
            "天數 8 9",
            "天數 ８",
            f"天數 {'9' * 5000}",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_trip_days_command(text)
                self.assertEqual(
                    str(raised.exception), INVALID_TRIP_DAYS_MESSAGE
                )

    def test_rejects_reset_with_extra_arguments(self) -> None:
        with self.assertRaises(CommandError) as raised:
            parse_trip_days_command("重設天數 8")
        self.assertEqual(str(raised.exception), RESET_TRIP_DAYS_USAGE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
