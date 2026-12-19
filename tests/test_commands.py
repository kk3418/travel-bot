from __future__ import annotations

import unittest
from datetime import date

from travelbot.bot.commands import (
    DATE_USAGE_MESSAGE,
    DESTINATION_USAGE_MESSAGE,
    HELP_USAGE_MESSAGE,
    INVALID_DATE_MESSAGE,
    INVALID_TRIP_DAYS_MESSAGE,
    QUERY_USAGE_MESSAGE,
    RESET_USAGE_MESSAGE,
    TELEGRAM_DATE_USAGE_MESSAGE,
    TELEGRAM_DESTINATION_USAGE_MESSAGE,
    TELEGRAM_INVALID_TRIP_DAYS_MESSAGE,
    TELEGRAM_QUERY_USAGE_MESSAGE,
    TELEGRAM_RESET_USAGE_MESSAGE,
    CommandError,
    SlashCommand,
    parse_slash_command,
)
from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL


class SlashCommandTests(unittest.TestCase):
    def test_query_and_reset_commands_are_recognized(self) -> None:
        self.assertEqual(parse_slash_command("/query"), SlashCommand("query"))
        self.assertEqual(
            parse_slash_command("  /query  "), SlashCommand("query")
        )
        self.assertEqual(parse_slash_command("/reset"), SlashCommand("reset"))
        self.assertEqual(parse_slash_command("/help"), SlashCommand("help"))

    def test_destination_get_and_set_commands(self) -> None:
        self.assertEqual(
            parse_slash_command("/destination"),
            SlashCommand("get_destination"),
        )
        self.assertEqual(
            parse_slash_command("/destination FUK"),
            SlashCommand("set_destination", destination="FUK"),
        )
        self.assertEqual(
            parse_slash_command("  /destination   fuk "),
            SlashCommand("set_destination", destination="fuk"),
        )

    def test_trip_days_get_and_set_commands(self) -> None:
        self.assertEqual(
            parse_slash_command("/days"), SlashCommand("get_trip_days")
        )
        self.assertEqual(
            parse_slash_command("/days 8"),
            SlashCommand("set_trip_days", trip_days=8),
        )
        self.assertEqual(
            parse_slash_command("   /days   2  "),
            SlashCommand("set_trip_days", trip_days=2),
        )
        self.assertEqual(
            parse_slash_command("/days 14"),
            SlashCommand("set_trip_days", trip_days=14),
        )

    def test_date_get_and_set_commands(self) -> None:
        self.assertEqual(parse_slash_command("/dates"), SlashCommand("get_dates"))
        self.assertEqual(
            parse_slash_command("/dates 2027-02-08 2027-02-21"),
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
            "/查詢",
            "/目的地",
            "/目的地 FUK",
            "/天數 8",
            "/日期 2027-02-08 2027-02-21",
            "/重設",
            "/start",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))

    def test_rejects_malformed_arguments_for_known_commands(self) -> None:
        cases = (
            ("/query 8", QUERY_USAGE_MESSAGE),
            ("/reset 8", RESET_USAGE_MESSAGE),
            ("/destination FUK extra", DESTINATION_USAGE_MESSAGE),
            ("/dates 2027-02-08", DATE_USAGE_MESSAGE),
            ("/dates 2027-02-08 2027-02-21 extra", DATE_USAGE_MESSAGE),
            ("/help extra", HELP_USAGE_MESSAGE),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), expected)

    def test_line_usage_examples_use_english_command_tokens(self) -> None:
        self.assertEqual(
            QUERY_USAGE_MESSAGE, "請直接傳送「/query」執行立即查詢。"
        )
        self.assertEqual(
            DESTINATION_USAGE_MESSAGE,
            "用法：/destination <3碼IATA>，例如：/destination FUK。",
        )
        self.assertEqual(
            INVALID_TRIP_DAYS_MESSAGE,
            "天數需為 2～14 的整數，例如：/days 6。",
        )
        self.assertEqual(
            DATE_USAGE_MESSAGE,
            "用法：/dates <YYYY-MM-DD> <YYYY-MM-DD>，"
            "例如：/dates 2027-02-08 2027-02-21。",
        )
        self.assertEqual(
            RESET_USAGE_MESSAGE,
            "請直接傳送「/reset」，即可清除個人設定。",
        )
        self.assertEqual(
            HELP_USAGE_MESSAGE,
            "請直接傳送「/help」查看指令說明。",
        )

    def test_rejects_invalid_trip_days_arguments(self) -> None:
        for text in (
            "/days 1",
            "/days 15",
            "/days 0",
            "/days abc",
            "/days 8.0",
            "/days +8",
            "/days 8 9",
            "/days ８",
            f"/days {'9' * 5000}",
        ):
            with self.subTest(text=text[:30]):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(
                    str(raised.exception), INVALID_TRIP_DAYS_MESSAGE
                )

    def test_rejects_invalid_date_arguments(self) -> None:
        for text in (
            "/dates 2027-2-8 2027-02-21",
            "/dates 20270208 2027-02-21",
            "/dates 2027-02-30 2027-03-01",
            "/dates 2027/02/08 2027-02-21",
            "/dates 2027-02-08 2027-02-08T00:00:00",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), INVALID_DATE_MESSAGE)


class TelegramSlashCommandTests(unittest.TestCase):
    def test_AC1_english_commands_are_recognized_on_telegram(self) -> None:
        self.assertEqual(
            parse_slash_command("/query", channel=TELEGRAM_CHANNEL),
            SlashCommand("query"),
        )
        self.assertEqual(
            parse_slash_command("  /query  ", channel=TELEGRAM_CHANNEL),
            SlashCommand("query"),
        )
        self.assertEqual(
            parse_slash_command("/destination", channel=TELEGRAM_CHANNEL),
            SlashCommand("get_destination"),
        )
        self.assertEqual(
            parse_slash_command(
                "  /destination   fuk ", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("set_destination", destination="fuk"),
        )
        self.assertEqual(
            parse_slash_command("/days", channel=TELEGRAM_CHANNEL),
            SlashCommand("get_trip_days"),
        )
        self.assertEqual(
            parse_slash_command("/days 8", channel=TELEGRAM_CHANNEL),
            SlashCommand("set_trip_days", trip_days=8),
        )
        self.assertEqual(
            parse_slash_command("/dates", channel=TELEGRAM_CHANNEL),
            SlashCommand("get_dates"),
        )
        self.assertEqual(
            parse_slash_command(
                "/dates 2027-02-08 2027-02-21", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand(
                "set_dates",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
        )
        self.assertEqual(
            parse_slash_command("/reset", channel=TELEGRAM_CHANNEL),
            SlashCommand("reset"),
        )

    def test_AC1_telegram_group_bot_suffix_is_stripped(self) -> None:
        self.assertEqual(
            parse_slash_command("/query@mybot", channel=TELEGRAM_CHANNEL),
            SlashCommand("query"),
        )
        self.assertEqual(
            parse_slash_command(
                "/destination@mybot fuk", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("set_destination", destination="fuk"),
        )
        self.assertEqual(
            parse_slash_command("/days@mybot 8", channel=TELEGRAM_CHANNEL),
            SlashCommand("set_trip_days", trip_days=8),
        )
        self.assertEqual(
            parse_slash_command("/reset@mybot", channel=TELEGRAM_CHANNEL),
            SlashCommand("reset"),
        )

    def test_AC2_AC3_channel_vocabularies_do_not_leak(self) -> None:
        for text in ("/help", "/help extra"):
            with self.subTest(channel="telegram", text=text):
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )
        for text in (
            "/query@mybot",
            "/destination@mybot fuk",
            "/days@mybot 8",
            "/dates@mybot 2027-02-08 2027-02-21",
            "/reset@mybot",
        ):
            with self.subTest(channel="line", text=text):
                self.assertIsNone(
                    parse_slash_command(text, channel=LINE_CHANNEL)
                )
        for text in (
            "/查詢",
            "/目的地 FUK",
            "/天數 8",
            "/日期 2027-02-08 2027-02-21",
            "/重設",
        ):
            with self.subTest(channel="telegram-old-chinese", text=text):
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )

    def test_AC5_telegram_usage_errors_use_english_examples(self) -> None:
        cases = (
            ("/query 8", TELEGRAM_QUERY_USAGE_MESSAGE),
            ("/reset 8", TELEGRAM_RESET_USAGE_MESSAGE),
            ("/destination FUK extra", TELEGRAM_DESTINATION_USAGE_MESSAGE),
            ("/dates 2027-02-08", TELEGRAM_DATE_USAGE_MESSAGE),
            (
                "/dates 2027-02-08 2027-02-21 extra",
                TELEGRAM_DATE_USAGE_MESSAGE,
            ),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), expected)

    def test_AC5_telegram_invalid_days_and_dates(self) -> None:
        for text in ("/days 1", "/days 15", "/days abc", "/days 8 9", "/days ８"):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(
                    str(raised.exception), TELEGRAM_INVALID_TRIP_DAYS_MESSAGE
                )
        for text in ("/dates 2027-2-8 2027-02-21", "/dates 2027-02-30 2027-03-01"):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), INVALID_DATE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
