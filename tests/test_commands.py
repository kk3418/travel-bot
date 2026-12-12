from __future__ import annotations

import unittest

from travelbot.commands import (
    UNSUPPORTED_ARGUMENT_MESSAGE,
    CommandError,
    parse_immediate_command,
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


if __name__ == "__main__":
    unittest.main()
