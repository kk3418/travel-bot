from __future__ import annotations

import unittest
from datetime import date

from travelbot.bot.commands import (
    AIRLINES_USAGE_MESSAGE,
    LINE_COMMAND_BUTTONS,
    NOTIFY_USAGE_MESSAGE,
    TELEGRAM_COMMAND_MENU,
    TELEGRAM_NOTIFY_USAGE_MESSAGE,
    DATE_USAGE_MESSAGE,
    DESTINATION_USAGE_MESSAGE,
    HELP_USAGE_MESSAGE,
    INVALID_AIRLINE_MESSAGE,
    INVALID_DATE_MESSAGE,
    QUERY_USAGE_MESSAGE,
    RESET_USAGE_MESSAGE,
    TELEGRAM_AIRLINES_USAGE_MESSAGE,
    TELEGRAM_DATE_USAGE_MESSAGE,
    TELEGRAM_DESTINATION_USAGE_MESSAGE,
    TELEGRAM_INVALID_AIRLINE_MESSAGE,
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

    def test_airlines_get_toggle_add_reset_commands(self) -> None:
        self.assertEqual(
            parse_slash_command("/airlines"), SlashCommand("get_airlines")
        )
        self.assertEqual(
            parse_slash_command("  /airlines  "),
            SlashCommand("get_airlines"),
        )
        self.assertEqual(
            parse_slash_command("/airlines toggle ci"),
            SlashCommand("toggle_airlines", airline_code="CI"),
        )
        self.assertEqual(
            parse_slash_command("/airlines toggle 9c"),
            SlashCommand("toggle_airlines", airline_code="9C"),
        )
        self.assertEqual(
            parse_slash_command("/airlines add"), SlashCommand("add_airlines")
        )
        self.assertEqual(
            parse_slash_command("/airlines reset"),
            SlashCommand("reset_airlines"),
        )

    def test_notify_get_set_and_disable_commands(self) -> None:
        self.assertEqual(
            parse_slash_command("/notify"), SlashCommand("get_notify")
        )
        self.assertEqual(
            parse_slash_command("  /notify  "), SlashCommand("get_notify")
        )
        self.assertEqual(
            parse_slash_command("/notify 09:00"),
            SlashCommand("set_notify", notify_time="09:00"),
        )
        self.assertEqual(
            parse_slash_command("/notify 00:00"),
            SlashCommand("set_notify", notify_time="00:00"),
        )
        self.assertEqual(
            parse_slash_command("/notify 23:59"),
            SlashCommand("set_notify", notify_time="23:59"),
        )
        self.assertEqual(
            parse_slash_command("/notify off"), SlashCommand("disable_notify")
        )
        self.assertEqual(
            parse_slash_command("/notify@mybot 21:30", channel=TELEGRAM_CHANNEL),
            SlashCommand("set_notify", notify_time="21:30"),
        )
        self.assertEqual(
            parse_slash_command("/notify@mybot off", channel=TELEGRAM_CHANNEL),
            SlashCommand("disable_notify"),
        )

    def test_notify_rejects_invalid_time_and_arguments(self) -> None:
        for text in (
            "/notify 9:00",
            "/notify 24:00",
            "/notify 23:60",
            "/notify 09:00:00",
            "/notify 0900",
            "/notify 09：00",
            "/notify on",
            "/notify OFF",
            "/notify 09:00 extra",
            "/notify off extra",
            "/notify abc",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), NOTIFY_USAGE_MESSAGE)
        with self.assertRaises(CommandError) as raised:
            parse_slash_command("/notify 9:00", channel=TELEGRAM_CHANNEL)
        self.assertEqual(str(raised.exception), TELEGRAM_NOTIFY_USAGE_MESSAGE)

    def test_line_command_buttons_and_telegram_menu_include_notify(self) -> None:
        self.assertEqual(
            LINE_COMMAND_BUTTONS,
            (
                ("指令說明", "/help"),
                ("立即查詢", "/query"),
                ("日期", "/dates"),
                ("目的地", "/destination"),
                ("航空", "/airlines"),
                ("推播", "/notify"),
                ("重設", "/reset"),
            ),
        )
        self.assertEqual(
            [command for command, _ in TELEGRAM_COMMAND_MENU],
            [
                "start",
                "query",
                "dates",
                "destination",
                "airlines",
                "notify",
                "reset",
            ],
        )
        notify_description = dict(TELEGRAM_COMMAND_MENU)["notify"]
        self.assertIn("推播", notify_description)
        self.assertIn("HH:MM", notify_description)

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

    def test_days_command_is_removed_and_old_chinese_commands_ignored(self) -> None:
        for text in (
            "",
            "   ",
            "你好",
            "立即查詢",
            "立即查詢 5",
            "天數 8",
            "天數",
            "重設天數",
            "/days",
            "/days 6",
            "/days 8 9",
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
            ("/airlines toggle", AIRLINES_USAGE_MESSAGE),
            ("/airlines toggle CI extra", AIRLINES_USAGE_MESSAGE),
            ("/airlines add CI", AIRLINES_USAGE_MESSAGE),
            ("/airlines reset now", AIRLINES_USAGE_MESSAGE),
            ("/airlines unknown", AIRLINES_USAGE_MESSAGE),
            ("/help extra", HELP_USAGE_MESSAGE),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), expected)

    def test_rejects_invalid_airline_toggle_codes(self) -> None:
        for text in (
            "/airlines toggle C",
            "/airlines toggle CAL",
            "/airlines toggle C1X",
            "/airlines toggle !!",
            "/airlines toggle ９C",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(
                    str(raised.exception), INVALID_AIRLINE_MESSAGE
                )

    def test_line_usage_examples_use_english_command_tokens(self) -> None:
        self.assertEqual(
            QUERY_USAGE_MESSAGE, "請直接傳送「/query」執行立即查詢。"
        )
        self.assertEqual(
            DESTINATION_USAGE_MESSAGE,
            "用法：/destination <3碼IATA>，例如：/destination FUK。",
        )
        self.assertEqual(
            DATE_USAGE_MESSAGE,
            "用法：/dates <出發日> <回程日>，"
            "例如：/dates 2027-02-08 2027-02-15。",
        )
        self.assertEqual(
            AIRLINES_USAGE_MESSAGE,
            "用法：/airlines 查看清單，或 /airlines toggle <2碼代碼>、"
            "/airlines add、/airlines reset。",
        )
        self.assertEqual(
            RESET_USAGE_MESSAGE,
            "請直接傳送「/reset」，即可清除個人設定。",
        )
        self.assertEqual(
            HELP_USAGE_MESSAGE,
            "請直接傳送「/help」查看指令說明。",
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
            parse_slash_command("/airlines", channel=TELEGRAM_CHANNEL),
            SlashCommand("get_airlines"),
        )
        self.assertEqual(
            parse_slash_command(
                "/airlines toggle ci", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("toggle_airlines", airline_code="CI"),
        )
        self.assertEqual(
            parse_slash_command(
                "/airlines add", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("add_airlines"),
        )
        self.assertEqual(
            parse_slash_command(
                "/airlines reset", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("reset_airlines"),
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
        self.assertIsNone(
            parse_slash_command("/days 6", channel=TELEGRAM_CHANNEL)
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
            parse_slash_command(
                "/airlines@mybot toggle ci", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("toggle_airlines", airline_code="CI"),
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
            "/airlines@mybot toggle ci",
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
            ("/airlines unknown", TELEGRAM_AIRLINES_USAGE_MESSAGE),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), expected)

    def test_AC5_telegram_invalid_airline_and_dates(self) -> None:
        for text in ("/airlines toggle C", "/airlines toggle C1X"):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(
                    str(raised.exception), TELEGRAM_INVALID_AIRLINE_MESSAGE
                )
        for text in ("/dates 2027-2-8 2027-02-21", "/dates 2027-02-30 2027-03-01"):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), INVALID_DATE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
