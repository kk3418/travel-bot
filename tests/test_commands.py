from __future__ import annotations

import unittest
from datetime import date

from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL
from travelbot.bot.commands import (
    AIRLINES_USAGE_MESSAGE,
    DATE_USAGE_MESSAGE,
    DESTINATION_USAGE_MESSAGE,
    HELP_USAGE_MESSAGE,
    INVALID_AIRLINE_MESSAGE,
    INVALID_DATE_MESSAGE,
    NOTIFY_USAGE_MESSAGE,
    QUERY_USAGE_MESSAGE,
    RESET_USAGE_MESSAGE,
    TELEGRAM_COMMAND_MENU,
    CommandError,
    SlashCommand,
    is_removed_line_setting_command,
    parse_slash_command,
)


class LineSlashCommandTests(unittest.TestCase):
    def test_AC9_line_keeps_only_query_and_help(self) -> None:
        self.assertEqual(parse_slash_command("/query"), SlashCommand("query"))
        self.assertEqual(
            parse_slash_command("  /query  "), SlashCommand("query")
        )
        self.assertEqual(parse_slash_command("/help"), SlashCommand("help"))
        self.assertEqual(
            parse_slash_command("  /help  "), SlashCommand("help")
        )

    def test_AC9_removed_line_setting_commands_are_ignored(self) -> None:
        removed = (
            "/destination",
            "/destination FUK",
            "/destination FUK extra",
            "/dates",
            "/dates 2027-02-08 2027-02-21",
            "/dates 2027-02-08",
            "/airlines",
            "/airlines toggle ci",
            "/airlines add",
            "/airlines reset",
            "/airlines unknown",
            "/notify",
            "/notify 09:00",
            "/notify off",
            "/notify 9:00",
            "/reset",
            "/reset 8",
        )
        for text in removed:
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))
                self.assertTrue(is_removed_line_setting_command(text))

    def test_AC9_old_chinese_and_start_slash_stay_unknown(self) -> None:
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
            "/foo",
            "/查詢嗎",
            "/查詢",
            "/目的地",
            "/目的地 FUK",
            "/天數 8",
            "/日期 2027-02-08 2027-02-21",
            "/重設",
            "/start",
            "/query@mybot",
            "/help@mybot",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))
                self.assertFalse(is_removed_line_setting_command(text))

    def test_line_malformed_kept_commands_raise_usage_errors(self) -> None:
        for text, expected in (
            ("/query 8", QUERY_USAGE_MESSAGE),
            ("/help extra", HELP_USAGE_MESSAGE),
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), expected)

    def test_help_usage_message_describes_settings_link(self) -> None:
        self.assertEqual(
            HELP_USAGE_MESSAGE,
            "請直接傳送「/help」取得設定頁連結。",
        )
        self.assertEqual(
            QUERY_USAGE_MESSAGE, "請直接傳送「/query」執行立即查詢。"
        )


class TelegramVocabularyTests(unittest.TestCase):
    def test_telegram_command_menu_is_unchanged(self) -> None:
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

    def test_usage_messages_are_unchanged(self) -> None:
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
                "/airlines toggle 9c", channel=TELEGRAM_CHANNEL
            ),
            SlashCommand("toggle_airlines", airline_code="9C"),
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
        self.assertEqual(
            parse_slash_command("/notify", channel=TELEGRAM_CHANNEL),
            SlashCommand("get_notify"),
        )
        self.assertEqual(
            parse_slash_command("/notify 09:00", channel=TELEGRAM_CHANNEL),
            SlashCommand("set_notify", notify_time="09:00"),
        )
        self.assertEqual(
            parse_slash_command("/notify off", channel=TELEGRAM_CHANNEL),
            SlashCommand("disable_notify"),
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
        self.assertEqual(
            parse_slash_command(
                "/notify@mybot 21:30", channel=TELEGRAM_CHANNEL
            ),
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
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), NOTIFY_USAGE_MESSAGE)

    def test_AC2_channel_vocabularies_do_not_leak(self) -> None:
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
            ("/query 8", QUERY_USAGE_MESSAGE),
            ("/reset 8", RESET_USAGE_MESSAGE),
            ("/destination FUK extra", DESTINATION_USAGE_MESSAGE),
            ("/dates 2027-02-08", DATE_USAGE_MESSAGE),
            (
                "/dates 2027-02-08 2027-02-21 extra",
                DATE_USAGE_MESSAGE,
            ),
            ("/airlines unknown", AIRLINES_USAGE_MESSAGE),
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
                    str(raised.exception), INVALID_AIRLINE_MESSAGE
                )
        for text in (
            "/dates 2027-2-8 2027-02-21",
            "/dates 2027-02-30 2027-03-01",
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), INVALID_DATE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
