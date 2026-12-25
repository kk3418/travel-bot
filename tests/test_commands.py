from __future__ import annotations

import unittest

from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL
from travelbot.bot.commands import (
    HELP_USAGE_MESSAGE,
    QUERY_USAGE_MESSAGE,
    TELEGRAM_COMMAND_MENU,
    CommandError,
    SlashCommand,
    is_removed_line_setting_command,
    is_removed_telegram_keyboard_text,
    is_removed_telegram_setting_command,
    parse_slash_command,
)


REMOVED_TEXTS = (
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

TELEGRAM_REMOVED_TEXTS = REMOVED_TEXTS + (
    "/destination@mybot kix",
    "/dates@mybot 2027-02-08 2027-03-01",
    "/airlines@mybot toggle ci",
    "/notify@mybot 09:00",
    "/reset@mybot",
)


class LineSlashCommandTests(unittest.TestCase):
    def test_AC13_line_keeps_only_query_and_help(self) -> None:
        self.assertEqual(parse_slash_command("/query"), SlashCommand("query"))
        self.assertEqual(
            parse_slash_command("  /query  "), SlashCommand("query")
        )
        self.assertEqual(parse_slash_command("/help"), SlashCommand("help"))
        self.assertEqual(
            parse_slash_command("  /help  "), SlashCommand("help")
        )

    def test_AC12_removed_line_setting_commands_are_ignored(self) -> None:
        for text in REMOVED_TEXTS:
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))
                self.assertTrue(is_removed_line_setting_command(text))

    def test_AC13_old_chinese_and_start_slash_stay_unknown_on_line(self) -> None:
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

    def test_AC13_line_malformed_kept_commands_raise_usage_errors(self) -> None:
        for text, expected in (
            ("/query 8", QUERY_USAGE_MESSAGE),
            ("/help extra", HELP_USAGE_MESSAGE),
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), expected)

    def test_usage_messages_describe_commands(self) -> None:
        self.assertEqual(
            HELP_USAGE_MESSAGE,
            "請直接傳送「/help」取得設定頁連結。",
        )
        self.assertEqual(
            QUERY_USAGE_MESSAGE, "請直接傳送「/query」執行立即查詢。"
        )


class TelegramCommandTests(unittest.TestCase):
    def test_AC11_telegram_command_menu_has_only_start_help_query(self) -> None:
        self.assertEqual(
            [command for command, _ in TELEGRAM_COMMAND_MENU],
            ["start", "help", "query"],
        )
        descriptions = dict(TELEGRAM_COMMAND_MENU)
        self.assertTrue(all(descriptions.values()))
        self.assertIn("設定", descriptions["help"])
        self.assertIn("查詢", descriptions["query"])

    def test_AC11_telegram_keeps_query_and_help_with_bot_suffix(self) -> None:
        for text in ("/query", "  /query  ", "/query@mybot"):
            with self.subTest(text=text):
                self.assertEqual(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL),
                    SlashCommand("query"),
                )
        for text in ("/help", "  /help  ", "/help@mybot"):
            with self.subTest(text=text):
                self.assertEqual(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL),
                    SlashCommand("help"),
                )

    def test_AC11_telegram_help_and_query_reject_extra_arguments(self) -> None:
        for text, expected in (
            ("/query 8", QUERY_USAGE_MESSAGE),
            ("/help extra", HELP_USAGE_MESSAGE),
            ("/help@mybot extra", HELP_USAGE_MESSAGE),
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), expected)

    def test_AC12_telegram_removed_setting_commands_are_ignored(self) -> None:
        for text in TELEGRAM_REMOVED_TEXTS:
            with self.subTest(text=text):
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )
                self.assertTrue(is_removed_telegram_setting_command(text))

    def test_AC12_telegram_old_date_keyboard_texts_are_removed_buttons(self) -> None:
        for text in ("2027-02-08", " 2027-02-15 "):
            with self.subTest(text=text):
                self.assertTrue(is_removed_telegram_keyboard_text(text))
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )
        for text in (
            "",
            "hello",
            "/query",
            "2027-2-8",
            "2027-02-30",
            "2027-02-08 extra",
            "20270208",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_removed_telegram_keyboard_text(text))

    def test_AC12_telegram_other_unknown_or_start_text_is_not_removed(self) -> None:
        for text in ("", "   ", "/start", "/start now", "/days", "/foo", "hello"):
            with self.subTest(text=text):
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )
                self.assertFalse(is_removed_telegram_setting_command(text))

    def test_AC12_unknown_channels_are_not_parsed(self) -> None:
        for text in ("/query", "/help", "/destination"):
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text, channel="sms"))


if __name__ == "__main__":
    unittest.main()
