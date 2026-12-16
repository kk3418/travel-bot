from __future__ import annotations

import unittest
from datetime import date

from travelbot.bot.commands import (
    DATE_USAGE_MESSAGE,
    DESTINATION_USAGE_MESSAGE,
    INVALID_DATE_MESSAGE,
    INVALID_TRIP_DAYS_MESSAGE,
    QUERY_USAGE_MESSAGE,
    RESET_USAGE_MESSAGE,
    CommandError,
    SlashCommand,
    parse_slash_command,
)


class SlashCommandTests(unittest.TestCase):
    def test_query_and_reset_commands_are_recognized(self) -> None:
        self.assertEqual(parse_slash_command("/查詢"), SlashCommand("query"))
        self.assertEqual(
            parse_slash_command("  /查詢  "), SlashCommand("query")
        )
        self.assertEqual(parse_slash_command("/重設"), SlashCommand("reset"))

    def test_destination_get_and_set_commands(self) -> None:
        self.assertEqual(
            parse_slash_command("/目的地"),
            SlashCommand("get_destination"),
        )
        self.assertEqual(
            parse_slash_command("/目的地 FUK"),
            SlashCommand("set_destination", destination="FUK"),
        )
        self.assertEqual(
            parse_slash_command("  /目的地   fuk "),
            SlashCommand("set_destination", destination="fuk"),
        )

    def test_trip_days_get_and_set_commands(self) -> None:
        self.assertEqual(
            parse_slash_command("/天數"), SlashCommand("get_trip_days")
        )
        self.assertEqual(
            parse_slash_command("/天數 8"),
            SlashCommand("set_trip_days", trip_days=8),
        )
        self.assertEqual(
            parse_slash_command("   /天數   2  "),
            SlashCommand("set_trip_days", trip_days=2),
        )
        self.assertEqual(
            parse_slash_command("/天數 14"),
            SlashCommand("set_trip_days", trip_days=14),
        )

    def test_date_get_and_set_commands(self) -> None:
        self.assertEqual(parse_slash_command("/日期"), SlashCommand("get_dates"))
        self.assertEqual(
            parse_slash_command("/日期 2027-02-08 2027-02-21"),
            SlashCommand(
                "set_dates",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
        )

    def test_old_chinese_commands_and_unknown_slash_are_ignored(self) -> None:
        for text in (
            "",
            "   ",
            "你好",
            "立即查詢",
            "立即查詢 5",
            "天數 8",
            "天數",
            "重設天數",
            "/foo",
            "/查詢嗎",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))

    def test_rejects_malformed_arguments_for_known_commands(self) -> None:
        cases = (
            ("/查詢 8", QUERY_USAGE_MESSAGE),
            ("/重設 8", RESET_USAGE_MESSAGE),
            ("/目的地 FUK extra", DESTINATION_USAGE_MESSAGE),
            ("/日期 2027-02-08", DATE_USAGE_MESSAGE),
            ("/日期 2027-02-08 2027-02-21 extra", DATE_USAGE_MESSAGE),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), expected)

    def test_rejects_invalid_trip_days_arguments(self) -> None:
        for text in (
            "/天數 1",
            "/天數 15",
            "/天數 0",
            "/天數 abc",
            "/天數 8.0",
            "/天數 +8",
            "/天數 8 9",
            "/天數 ８",
            f"/天數 {'9' * 5000}",
        ):
            with self.subTest(text=text[:30]):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(
                    str(raised.exception), INVALID_TRIP_DAYS_MESSAGE
                )

    def test_rejects_invalid_date_arguments(self) -> None:
        for text in (
            "/日期 2027-2-8 2027-02-21",
            "/日期 20270208 2027-02-21",
            "/日期 2027-02-30 2027-03-01",
            "/日期 2027/02/08 2027-02-21",
            "/日期 2027-02-08 2027-02-08T00:00:00",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), INVALID_DATE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
