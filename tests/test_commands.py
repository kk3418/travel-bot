from __future__ import annotations

import unittest

from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL
from travelbot.bot.commands import (
    RESULT_USAGE_MESSAGE,
    SETTINGS_USAGE_MESSAGE,
    TELEGRAM_COMMAND_MENU,
    CommandError,
    SlashCommand,
    is_removed_line_command,
    is_removed_telegram_command,
    is_removed_telegram_keyboard_text,
    parse_slash_command,
)


REMOVED_TEXTS = (
    "/query",
    "/query 8",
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
    "/help",
    "/help extra",
)

TELEGRAM_REMOVED_TEXTS = REMOVED_TEXTS + (
    "/query@mybot",
    "/query@mybot 8",
    "/help",
    "/help extra",
    "/help@mybot",
    "/help@mybot extra",
    "/destination@mybot kix",
    "/dates@mybot 2027-02-08 2027-03-01",
    "/airlines@mybot toggle ci",
    "/notify@mybot 09:00",
    "/reset@mybot",
)


class LineSlashCommandTests(unittest.TestCase):
    def test_AC1_line_keeps_result_and_settings(self) -> None:
        self.assertEqual(parse_slash_command("/result"), SlashCommand("result"))
        self.assertEqual(
            parse_slash_command("  /result  "), SlashCommand("result")
        )
        self.assertEqual(
            parse_slash_command("/settings"), SlashCommand("settings")
        )
        self.assertEqual(
            parse_slash_command("  /settings  "), SlashCommand("settings")
        )

    def test_AC2_removed_line_commands_are_ignored(self) -> None:
        for text in REMOVED_TEXTS:
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))
                self.assertTrue(is_removed_line_command(text))

    def test_AC1_AC2_old_chinese_and_unknown_slash_stay_unknown_on_line(self) -> None:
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
            "/result@mybot",
            "/help@mybot",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text))
                self.assertFalse(is_removed_line_command(text))

    def test_AC1_line_malformed_kept_commands_raise_usage_errors(self) -> None:
        for text, expected in (
            ("/result 8", RESULT_USAGE_MESSAGE),
            ("/settings extra", SETTINGS_USAGE_MESSAGE),
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text)
                self.assertEqual(str(raised.exception), expected)

    def test_usage_messages_describe_commands(self) -> None:
        self.assertEqual(
            SETTINGS_USAGE_MESSAGE,
            "請直接傳送「/settings」取得設定頁連結。",
        )
        self.assertEqual(
            RESULT_USAGE_MESSAGE, "請直接傳送「/result」執行立即查詢。"
        )


class TelegramCommandTests(unittest.TestCase):
    def test_AC3_telegram_command_menu_has_only_start_and_result(self) -> None:
        self.assertEqual(
            [command for command, _ in TELEGRAM_COMMAND_MENU],
            ["start", "result"],
        )
        descriptions = dict(TELEGRAM_COMMAND_MENU)
        self.assertTrue(all(descriptions.values()))
        self.assertEqual(descriptions["result"], "立即查詢")
        self.assertNotIn("help", descriptions)
        self.assertNotIn("query", descriptions)

    def test_AC1_telegram_keeps_result_with_bot_suffix(self) -> None:
        for text in ("/result", "  /result  ", "/result@mybot"):
            with self.subTest(text=text):
                self.assertEqual(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL),
                    SlashCommand("result"),
                )

    def test_AC1_telegram_result_rejects_extra_arguments(self) -> None:
        for text, expected in (
            ("/result 8", RESULT_USAGE_MESSAGE),
            ("/result@mybot extra", RESULT_USAGE_MESSAGE),
        ):
            with self.subTest(text=text):
                with self.assertRaises(CommandError) as raised:
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                self.assertEqual(str(raised.exception), expected)

    def test_AC2_AC5_telegram_removed_commands_are_ignored(self) -> None:
        for text in TELEGRAM_REMOVED_TEXTS:
            with self.subTest(text=text):
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )
                self.assertTrue(is_removed_telegram_command(text))

    def test_AC2_telegram_old_date_keyboard_texts_are_removed_buttons(self) -> None:
        for text in ("2027-02-08", " 2027-02-15 "):
            with self.subTest(text=text):
                self.assertTrue(is_removed_telegram_keyboard_text(text))
                self.assertIsNone(
                    parse_slash_command(text, channel=TELEGRAM_CHANNEL)
                )
        for text in (
            "",
            "hello",
            "/result",
            "/help",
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
                self.assertFalse(is_removed_telegram_command(text))

    def test_AC12_unknown_channels_are_not_parsed(self) -> None:
        for text in ("/query", "/help", "/result", "/destination"):
            with self.subTest(text=text):
                self.assertIsNone(parse_slash_command(text, channel="sms"))


if __name__ == "__main__":
    unittest.main()
