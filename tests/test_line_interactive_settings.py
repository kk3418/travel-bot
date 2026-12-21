from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    FakeTelegramClient,
    expected_line_command_quick_reply_items,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
)
from travelbot.api import _line_event_to_inbound
from travelbot.bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from travelbot.bot.commands import HELP_USAGE_MESSAGE, NOTIFY_USAGE_MESSAGE
from travelbot.bot.line import LineApiError, _message_objects, compose_carousel
from travelbot.bot.message import (
    CarouselMessage,
    LineDatePickerAction,
    StatusMessage,
)
from travelbot.bot.telegram import message_payloads
from travelbot.models import SearchOutcome, UserNotifySettings, UserSearchSettings
from travelbot.service import (
    AIRLINES_ADD_PROMPT,
    AIRLINES_AT_LEAST_ONE_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    TravelBotService,
)
from travelbot.store import NotificationStore

CLOCK = datetime(2027, 1, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def make_offers(
    count: int,
    *,
    departure_date: date = date(2027, 2, 8),
    return_date: date = date(2027, 2, 13),
) -> tuple:
    return tuple(
        make_offer(
            departure_date=departure_date,
            return_date=return_date,
            departure_time=time(8, index),
            total_price_twd=10_000 + index * 100,
        )
        for index in range(count)
    )


def menu_buttons(payload: dict) -> list[tuple[str, str]]:
    contents = payload["contents"]["body"]["contents"]
    return [
        (node["action"]["label"], node["action"]["text"])
        for node in contents
        if node.get("type") == "button"
    ]


class LineInteractiveSettingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(
            Path(self.temp_dir.name),
            telegram_bot_token="test-token",
        )
        self.store = NotificationStore(":memory:")
        self.provider = FakeFlightProvider(
            (make_date_result(date(2027, 2, 8), offers=(make_offer(),)),)
        )
        self.line = FakeLineClient()
        self.telegram = FakeTelegramClient()
        self.service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter(
                {LINE_CHANNEL: self.line, TELEGRAM_CHANNEL: self.telegram}
            ),
            self.store,
            clock=lambda: CLOCK,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def _line_event(
        self,
        text: str = "",
        *,
        kind: str = "message",
        user: str = "U-1",
        postback_data: str = "",
        postback_date: date | None = None,
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(LINE_CHANNEL, user),
            target=ReplyTarget(
                f"reply-{user}-{len(self.line.replies)}", channel=LINE_CHANNEL
            ),
            kind=kind,
            text=text,
            postback_data=postback_data,
            postback_date=postback_date,
        )

    def _telegram_event(
        self,
        text: str = "",
        *,
        kind: str = "message",
        chat_id: str = "123",
    ) -> InboundEvent:
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, chat_id),
            target=ReplyTarget(chat_id, channel=TELEGRAM_CHANNEL),
            kind=kind,
            text=text,
        )

    def _last_line_message(self) -> StatusMessage:
        message = self.line.replies[-1][1]
        assert isinstance(message, StatusMessage)
        return message

    def _line_payload(self, message: StatusMessage | None = None) -> dict:
        return _message_objects((message or self._last_line_message(),))[0]

    def _picker_action(self, message: StatusMessage | None = None) -> dict:
        items = self._line_payload(message)["quickReply"]["items"]
        self.assertEqual(len(items), 8)
        self.assertLessEqual(len(items), 13)
        expected = expected_line_command_quick_reply_items()
        self.assertEqual(items[0], expected[0])
        self.assertEqual(items[1]["action"]["type"], "datetimepicker")
        self.assertEqual(items[2:], expected[1:])
        return items[1]["action"]

    async def _postback(
        self,
        data: str,
        selected: date | None,
        *,
        user: str = "U-1",
    ) -> None:
        await self.service.handle_inbound(
            self._line_event(
                kind="postback",
                user=user,
                postback_data=data,
                postback_date=selected,
            )
        )

    async def test_AC1_bare_destination_prompts_then_applies_next_line_message(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/destination"))
        message = self._last_line_message()
        self.assertIn("目前旅遊目的地：FUK（出發地：TPE）", message.text)
        self.assertIn("3 碼 IATA", message.text)
        self.assertIsNone(message.reply_markup)
        self.assertIsNone(message.line_date_picker)
        self.assertEqual(
            self._line_payload()["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._line_event("kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        self.assertEqual(
            self._last_line_message().text,
            "已將旅遊目的地設為 KIX（TPE ⇄ KIX）。",
        )
        self.assertEqual(len(self._line_payload()["quickReply"]["items"]), 7)
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("nrt"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC1_invalid_destination_clears_pending_without_changes(
        self,
    ) -> None:
        for raw, expected in (
            ("XX", "目的地需為 3 碼 IATA 機場代碼。"),
            ("TPE", "目的地不得與出發地相同（TPE）。"),
        ):
            with self.subTest(raw=raw):
                await self.service.handle_inbound(self._line_event("/destination"))
                await self.service.handle_inbound(self._line_event(raw))
                self.assertEqual(self._last_line_message().text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(self._line_event("KIX"))
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC_A4_removed_days_command_is_silently_ignored_and_cancels_pending(
        self,
    ) -> None:
        for text in ("/days", "/days 8"):
            with self.subTest(text=text):
                await self.service.handle_inbound(self._line_event("/destination"))
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(self._line_event(text))
                self.assertEqual(len(self.line.replies), reply_count)
                await self.service.handle_inbound(self._line_event("kix"))
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC_A4_removed_days_command_preserves_saved_settings(
        self,
    ) -> None:
        saved = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            airlines=("BR", "CI"),
        )
        self.store.save_user_search_settings("line:U-1", saved, CLOCK)
        for text in ("/days", "/days 8", "/days 15"):
            with self.subTest(text=text):
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(self._line_event(text))
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"), saved
                )
        self.assertFalse(hasattr(saved, "trip_days"))
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC3_AC4_bare_dates_picker_postbacks_and_two_step_save(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        message = self._last_line_message()
        self.assertIn("目前出發日期：2027-01-02（回程日期：2027-01-09）", message.text)
        self.assertIn("YYYY-MM-DD", message.text)
        self.assertNotIn("天數", message.text)
        self.assertIsNone(message.reply_markup)
        start_action = self._picker_action(message)
        self.assertEqual(
            start_action,
            {
                "type": "datetimepicker",
                "label": "選擇出發日期",
                "data": "line_settings:dates_start",
                "mode": "date",
                "max": "2100-12-30",
            },
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self._postback(start_action["data"], date(2027, 2, 8))
        end_message = self._last_line_message()
        self.assertIn("出發日期：2027-02-08。", end_message.text)
        self.assertIn("YYYY-MM-DD", end_message.text)
        self.assertNotIn("天數", end_message.text)
        end_action = self._picker_action(end_message)
        self.assertEqual(
            end_action,
            {
                "type": "datetimepicker",
                "label": "選擇回程日期",
                "data": "line_settings:dates_end",
                "mode": "date",
                "initial": "2027-02-08",
                "min": "2027-02-08",
                "max": "2100-12-31",
            },
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self._postback(end_action["data"], date(2027, 2, 21))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 21)
            ),
        )
        self.assertEqual(
            self._last_line_message().text,
            "已將出發日期設為 2027-02-08、回程日期設為 2027-02-21。",
        )
        self.assertIsNone(self._last_line_message().line_date_picker)
        self.assertEqual(len(self._line_payload()["quickReply"]["items"]), 7)
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-03-01"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").date_start,
            date(2027, 2, 8),
        )

    async def test_AC4_line_dates_manual_and_mixed_picker_inputs(self) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        self.assertIn(
            "出發日期：2027-02-08。", self._last_line_message().text
        )
        self.assertEqual(
            self._picker_action()["min"], "2027-02-08"
        )
        await self.service.handle_inbound(self._line_event("2027-03-15"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 15)
            ),
        )

        self.store.clear_user_search_settings("line:U-1")
        await self.service.handle_inbound(self._line_event("/dates"))
        start_action = self._picker_action()
        await self._postback(start_action["data"], date(2027, 3, 1))
        await self.service.handle_inbound(self._line_event("2027-03-07"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 3, 1), date_end=date(2027, 3, 7)
            ),
        )

        self.store.clear_user_search_settings("line:U-1")
        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2027-03-01"))
        end_action = self._picker_action()
        await self._postback(end_action["data"], date(2027, 3, 7))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 3, 1), date_end=date(2027, 3, 7)
            ),
        )

    async def test_AC5_line_date_invalid_format_clears_pending(
        self,
    ) -> None:
        cases = (
            (("/dates", "2027/02/08"), "日期格式需為 YYYY-MM-DD。"),
            (
                ("/dates", "2027-02-08", "2027/02/21"),
                "日期格式需為 YYYY-MM-DD。",
            ),
        )
        for steps, expected in cases:
            with self.subTest(steps=steps):
                for step in steps:
                    await self.service.handle_inbound(self._line_event(step))
                self.assertEqual(self._last_line_message().text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(
                    self._line_event("2027-02-08")
                )
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )

    async def test_AC5_line_date_rule_errors_clear_pending_and_preserve_settings(
        self,
    ) -> None:
        saved = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            airlines=("CI",),
        )
        cases = (
            (
                UserSearchSettings(),
                ("/dates", "2027-02-21", "2027-02-08"),
                "出發日不得晚於回程日。",
            ),
            (
                UserSearchSettings(),
                ("/dates", "2026-12-31", "2027-01-05"),
                "出發日不得早於今天。",
            ),
            (
                saved,
                ("/dates", "2027-02-09", "2027-02-08"),
                "出發日不得晚於回程日。",
            ),
        )
        for baseline, steps, expected in cases:
            with self.subTest(steps=steps):
                self.store.clear_user_search_settings("line:U-1")
                if baseline != UserSearchSettings():
                    self.store.save_user_search_settings(
                        "line:U-1", baseline, CLOCK
                    )
                for step in steps:
                    await self.service.handle_inbound(self._line_event(step))
                self.assertEqual(self._last_line_message().text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"), baseline
                )
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(
                    self._line_event("2027-02-08")
                )
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"), baseline
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC5_ADD1_line_date_picker_range_boundaries(self) -> None:
        self.store.clear_user_search_settings("line:U-1")
        for raw in ("1899-12-31", "2100-12-31", "9999-12-31"):
            with self.subTest(raw=raw):
                await self.service.handle_inbound(self._line_event("/dates"))
                await self.service.handle_inbound(self._line_event(raw))
                self.assertEqual(
                    self._last_line_message().text, "日期超出可選範圍。"
                )
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(
                    self._line_event("2027-02-08")
                )
                self.assertEqual(len(self.line.replies), reply_count)

        # The maximum interactive departure date still yields a valid end
        # picker with min=start and max=2100-12-31.
        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2100-12-30"))
        end_action = self._picker_action()
        self.assertEqual(
            (
                end_action["initial"],
                end_action["min"],
                end_action["max"],
            ),
            ("2100-12-30", "2100-12-30", "2100-12-31"),
        )
        await self.service.handle_inbound(self._line_event("2101-01-01"))
        self.assertEqual(
            self._last_line_message().text, "日期超出可選範圍。"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2100-12-31"))
        self.assertEqual(len(self.line.replies), reply_count)

        self.store.clear_user_search_settings("line:U-1")
        await self.service.handle_inbound(self._line_event("/dates"))
        await self._postback("line_settings:dates_start", date(2100, 12, 31))
        self.assertEqual(
            self._last_line_message().text, "日期超出可選範圍。"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(len(self.line.replies), reply_count)

        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2100-12-30"))
        await self.service.handle_inbound(self._line_event("2100-12-31"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2100, 12, 30),
                date_end=date(2100, 12, 31),
            ),
        )

    async def test_AC1_AC3_help_command_shows_welcome_and_cancels_pending(
        self,
    ) -> None:
        saved_settings = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 21),
            airlines=("CI", "JL"),
        )
        self.store.save_user_search_settings("line:U-1", saved_settings, CLOCK)
        await self.service.handle_inbound(self._line_event("/destination"))
        self.assertEqual(len(self.line.replies), 1)

        await self.service.handle_inbound(self._line_event("/help"))
        self.assertEqual(len(self.line.replies), 2)
        help_message = self._last_line_message()
        self.assertIn("歡迎", help_message.text)
        self.assertIn("TPE ⇄ FUK", help_message.text)
        for command in (
            "/query",
            "/destination",
            "/airlines",
            "/dates",
            "/notify",
            "/reset",
        ):
            self.assertIn(command, help_message.text)
        self.assertIn("/notify [HH:MM|off]", help_message.text)
        self.assertIn("24 小時制", help_message.text)
        self.assertNotIn("/days", help_message.text)
        for chinese in ("/查詢", "/目的地", "/天數", "/日期", "/重設"):
            self.assertNotIn(chinese, help_message.text)
        self.assertEqual(
            self._line_payload()["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        self.assertIsNone(help_message.line_date_picker)

        # The pending destination prompt was cancelled; next text is ignored.
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("kix"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            saved_settings,
        )

        await self.service.handle_inbound(self._line_event(kind="welcome"))
        self.assertEqual(self._last_line_message().text, help_message.text)

        await self.service.handle_inbound(self._line_event("/help extra"))
        self.assertEqual(
            self._last_line_message().text, HELP_USAGE_MESSAGE
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            saved_settings,
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC2_old_chinese_and_start_slash_cancel_pending_silently(
        self,
    ) -> None:
        for text in (
            "/查詢",
            "/目的地 FUK",
            "/天數 8",
            "/日期 2027-02-08 2027-02-21",
            "/重設",
            "/start",
            "/days",
            "/days 8",
        ):
            with self.subTest(text=text):
                await self.service.handle_inbound(
                    self._line_event("/destination")
                )
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(self._line_event(text))
                self.assertEqual(len(self.line.replies), reply_count)
                await self.service.handle_inbound(self._line_event("kix"))
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC6_line_slash_commands_cancel_pending_before_executing(
        self,
    ) -> None:
        self.provider.results = (
            make_date_result(
                date(2027, 1, 2),
                return_date=date(2027, 1, 9),
                offers=(
                    make_offer(
                        departure_date=date(2027, 1, 2),
                        return_date=date(2027, 1, 9),
                    ),
                ),
            ),
        )
        await self.service.handle_inbound(self._line_event("/destination"))
        await self.service.handle_inbound(self._line_event("/destination kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)

        await self.service.handle_inbound(self._line_event("/destination"))
        await self.service.handle_inbound(self._line_event("/query"))
        self.assertEqual(
            self._last_line_message().text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.line.push_requests), 1)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)

        await self.service.handle_inbound(self._line_event("/dates"))
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("/days 8"))
        self.assertEqual(len(self.line.replies), reply_count)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-1").date_start
        )

        await self.service.handle_inbound(self._line_event("/destination"))
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("/foo"))
        self.assertEqual(len(self.line.replies), reply_count)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)

        await self.service.handle_inbound(self._line_event("/destination"))
        await self.service.handle_inbound(self._line_event(kind="welcome"))
        self.assertIn("歡迎", self._last_line_message().text)
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("FUK"))
        self.assertEqual(len(self.line.replies), reply_count)

    async def test_AC6_line_reset_cancels_pending_and_resets_settings(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/destination kix"))
        await self.service.handle_inbound(
            self._line_event("/dates 2027-02-08 2027-03-01")
        )
        await self.service.handle_inbound(
            self._line_event("/airlines toggle CI")
        )
        self.assertIsNotNone(
            self.store.get_user_search_settings("line:U-1").airlines
        )
        await self.service.handle_inbound(self._line_event("/destination"))
        await self.service.handle_inbound(self._line_event("/reset"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        reset_text = self._last_line_message().text
        self.assertIn("FUK", reset_text)
        self.assertIn("出發日期：2027-01-02", reset_text)
        self.assertIn("回程日期：2027-01-09", reset_text)
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("天", reset_text)
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-21"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC7_line_pending_per_user_and_cleared_on_restart(self) -> None:
        await self.service.handle_inbound(self._line_event("/dates", user="U-1"))
        await self.service.handle_inbound(
            self._line_event("2027-03-01", user="U-2")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(
            self._line_event("2027-02-08", user="U-1")
        )
        await self.service.handle_inbound(self._line_event("/dates", user="U-2"))
        await self.service.handle_inbound(
            self._line_event("2027-03-01", user="U-2")
        )
        await self.service.handle_inbound(
            self._line_event("2027-02-21", user="U-1")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 21)
            ),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(
            self._line_event("2027-03-07", user="U-2")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(
                date_start=date(2027, 3, 1), date_end=date(2027, 3, 7)
            ),
        )

        await self.service.handle_inbound(self._line_event("/dates", user="U-1"))
        restarted_line = FakeLineClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({LINE_CHANNEL: restarted_line}),
            self.store,
            clock=lambda: CLOCK,
        )
        await restarted.handle_inbound(self._line_event("2027-04-01", user="U-1"))
        self.assertEqual(restarted_line.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 21)
            ),
        )
        await restarted.handle_inbound(
            self._line_event(
                kind="postback",
                user="U-1",
                postback_data="line_settings:dates_start",
                postback_date=date(2027, 4, 2),
            )
        )
        self.assertEqual(restarted_line.replies, [])

    async def test_AC8_postback_without_matching_pending_is_silent_and_preserves_pending(
        self,
    ) -> None:
        reply_count = len(self.line.replies)
        await self._postback("line_settings:dates_start", date(2027, 2, 8))
        self.assertEqual(len(self.line.replies), reply_count)

        await self.service.handle_inbound(self._line_event("/destination"))
        reply_count = len(self.line.replies)
        await self._postback("line_settings:dates_start", date(2027, 2, 8))
        self.assertEqual(len(self.line.replies), reply_count)
        await self.service.handle_inbound(self._line_event("kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )

        await self.service.handle_inbound(self._line_event("/dates"))
        reply_count = len(self.line.replies)
        await self._postback("line_settings:dates_end", date(2027, 2, 8))
        self.assertEqual(len(self.line.replies), reply_count)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertIn(
            "出發日期：2027-02-08。", self._last_line_message().text
        )

        reply_count = len(self.line.replies)
        await self._postback("line_settings:dates_start", date(2027, 2, 9))
        self.assertEqual(len(self.line.replies), reply_count)
        await self._postback("line_settings:dates_end", None)
        self.assertEqual(len(self.line.replies), reply_count)
        await self.service.handle_inbound(self._line_event("2027-02-21"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 21),
            ),
        )

    async def test_AC8_postback_rule_error_replies_error_and_clears_pending(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        await self._postback("line_settings:dates_start", date(2027, 2, 8))
        await self._postback("line_settings:dates_end", date(2027, 2, 7))
        self.assertEqual(
            self._last_line_message().text,
            "出發日不得晚於回程日。",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-21"))
        self.assertEqual(len(self.line.replies), reply_count)

    async def test_AC5_AC6_AC7_line_prompt_failure_clears_pending(self) -> None:
        class FailingLineClient(FakeLineClient):
            def __init__(self) -> None:
                super().__init__()
                self.fail_next_reply = False

            async def reply(self, target, messages) -> None:
                if self.fail_next_reply:
                    self.fail_next_reply = False
                    raise LineApiError("mock prompt failure")
                await super().reply(target, messages)

        for action in ("/destination", "/airlines add", "/dates"):
            with self.subTest(action=action):
                client = FailingLineClient()
                service = TravelBotService(
                    self.settings,
                    self.provider,
                    TransportRouter({LINE_CHANNEL: client}),
                    self.store,
                    clock=lambda: CLOCK,
                )
                client.fail_next_reply = True
                await service.handle_inbound(self._line_event(action))
                self.assertEqual(client.replies, [])
                await service.handle_inbound(self._line_event("hello"))
                self.assertEqual(client.replies, [])
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"),
                    UserSearchSettings(),
                )

        client = FailingLineClient()
        service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({LINE_CHANNEL: client}),
            self.store,
            clock=lambda: CLOCK,
        )
        await service.handle_inbound(self._line_event("/dates"))
        self.assertEqual(len(client.replies), 1)
        client.fail_next_reply = True
        await service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(len(client.replies), 1)
        await service.handle_inbound(self._line_event("2027-02-21"))
        self.assertEqual(len(client.replies), 1)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

    async def test_AC5_AC6_AC10_failed_line_prompt_does_not_clear_newer_same_pending(
        self,
    ) -> None:
        class RacingLineClient(FakeLineClient):
            def __init__(self) -> None:
                super().__init__()
                self.first_started = asyncio.Event()
                self.release_first = asyncio.Event()
                self.second_done = asyncio.Event()
                self.reply_calls = 0

            async def reply(self, target, messages) -> None:
                self.reply_calls += 1
                call_number = self.reply_calls
                if call_number == 1:
                    self.first_started.set()
                    await self.release_first.wait()
                    raise LineApiError("mock first prompt failure")
                await super().reply(target, messages)
                if call_number == 2:
                    self.second_done.set()

        client = RacingLineClient()
        service = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({LINE_CHANNEL: client}),
            self.store,
            clock=lambda: CLOCK,
        )
        first_prompt = asyncio.create_task(
            service.handle_inbound(self._line_event("/destination"))
        )
        try:
            await asyncio.wait_for(client.first_started.wait(), timeout=1)
            second_prompt = asyncio.create_task(
                service.handle_inbound(self._line_event("/destination"))
            )
            await asyncio.wait_for(client.second_done.wait(), timeout=1)
            client.release_first.set()
            await asyncio.wait_for(
                asyncio.gather(first_prompt, second_prompt), timeout=1
            )
        finally:
            client.release_first.set()
            await asyncio.gather(first_prompt, return_exceptions=True)
        self.assertEqual(len(client.replies), 1)
        await service.handle_inbound(self._line_event("kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        self.assertEqual(
            client.replies[-1][1].text,
            "已將旅遊目的地設為 KIX（TPE ⇄ KIX）。",
        )


    async def test_AC14_postback_registers_user_even_without_pending(self) -> None:
        await self.service.handle_inbound(
            self._line_event(
                kind="postback",
                user="U-9",
                postback_data="line_settings:dates_start",
                postback_date=date(2027, 2, 8),
            )
        )
        self.assertEqual(self.line.replies, [])
        self.assertEqual(
            self.store.list_recipients(), (("line", "U-9"),)
        )

        await self.service.handle_inbound(self._line_event("/dates"))
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(
            self._line_event(
                user="U-9",
                kind="postback",
                postback_data="line_settings:dates_start",
                postback_date=date(2027, 2, 8),
            )
        )
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.list_recipients(),
            (("line", "U-9"), ("line", "U-1")),
        )

    async def test_AC_A5_line_dates_interactive_long_range_and_same_day(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        await self._postback("line_settings:dates_start", date(2027, 2, 8))
        end_action = self._picker_action()
        self.assertEqual(end_action["max"], "2100-12-31")
        self.assertEqual(end_action["min"], "2027-02-08")
        await self._postback("line_settings:dates_end", date(2027, 3, 15))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 3, 15)
            ),
        )
        self.assertEqual(self._line_payload()["quickReply"]["items"],
                         expected_line_command_quick_reply_items())

        self.store.clear_user_search_settings("line:U-1")
        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 8)
            ),
        )

        self.store.clear_user_search_settings("line:U-1")
        await self.service.handle_inbound(self._line_event("/dates"))
        await self._postback("line_settings:dates_start", date(2027, 2, 8))
        await self._postback("line_settings:dates_end", date(2027, 2, 8))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 8)
            ),
        )

    async def test_AC_A5_line_dates_interactive_past_start_rejected(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2026-12-31"))
        await self.service.handle_inbound(self._line_event("2027-01-05"))
        self.assertEqual(
            self._last_line_message().text, "出發日不得早於今天。"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC_A5_line_dates_direct_command_long_today_same_day_and_range(
        self,
    ) -> None:
        await self.service.handle_inbound(
            self._line_event("/dates 2027-01-01 2027-03-01")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 1, 1), date_end=date(2027, 3, 1)
            ),
        )
        self.assertEqual(
            self._last_line_message().text,
            "已將出發日期設為 2027-01-01、回程日期設為 2027-03-01。",
        )
        await self.service.handle_inbound(
            self._line_event("/dates 2027-02-08 2027-02-08")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 8)
            ),
        )
        # Direct /dates validates dates/today/order only; it does not apply the
        # LINE interactive date-picker platform bounds.
        await self.service.handle_inbound(
            self._line_event("/dates 2101-01-01 2101-02-01")
        )
        baseline = UserSearchSettings(
            date_start=date(2101, 1, 1), date_end=date(2101, 2, 1)
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"), baseline
        )
        for command, expected in (
            ("/dates 2026-12-31 2027-01-05", "出發日不得早於今天。"),
            ("/dates 2027-02-09 2027-02-08", "出發日不得晚於回程日。"),
            ("/dates 2027/02/08 2027-02-09", "日期格式需為 YYYY-MM-DD。"),
            ("/dates 2027-02-08 2027-02-30", "日期格式需為 YYYY-MM-DD。"),
        ):
            with self.subTest(command=command):
                await self.service.handle_inbound(self._line_event(command))
                self.assertEqual(self._last_line_message().text, expected)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"), baseline
                )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC_A5_line_dates_slash_cancels_pending(self) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("/destination kix"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").destination, "KIX"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-1").date_start
        )

        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        await self.service.handle_inbound(self._line_event("/help"))
        self.assertIn("歡迎", self._last_line_message().text)
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-21"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertIsNone(
            self.store.get_user_search_settings("line:U-1").date_start
        )

    async def test_AC_A7_line_airlines_menu_toggle_persist_last_and_reset(
        self,
    ) -> None:
        config_codes = tuple(sorted(self.settings.airlines))
        await self.service.handle_inbound(self._line_event("/airlines"))
        message = self._last_line_message()
        self.assertIn("目前航空公司：", message.text)
        self.assertIsNotNone(message.line_menu)
        payload = self._line_payload()
        self.assertEqual(payload["type"], "flex")
        self.assertEqual(payload["altText"], message.text)
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        expected_buttons = [
            (f"✅ {code}", f"/airlines toggle {code}")
            for code in config_codes
        ] + [("新增代碼", "/airlines add"), ("重設", "/airlines reset")]
        self.assertEqual(menu_buttons(payload), expected_buttons)
        self.assertEqual(
            payload["contents"]["body"]["contents"][0]["text"],
            "航空公司設定",
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(
            self._line_event("/airlines toggle CI")
        )
        expected_without_ci = tuple(
            code for code in config_codes if code != "CI"
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            expected_without_ci,
        )
        self.assertIn(
            "目前航空公司：" + "、".join(expected_without_ci),
            self._last_line_message().text,
        )
        buttons = menu_buttons(self._line_payload())
        self.assertIn(("⬜ CI", "/airlines toggle CI"), buttons)
        self.assertNotIn(("✅ CI", "/airlines toggle CI"), buttons)

        await self.service.handle_inbound(
            self._line_event("/airlines toggle CI")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            config_codes,
        )
        buttons = menu_buttons(self._line_payload())
        self.assertIn(("✅ CI", "/airlines toggle CI"), buttons)

        # Removing the last airline is rejected and keeps the setting.
        self.store.save_user_search_settings(
            "line:U-2", UserSearchSettings(airlines=("CI",)), CLOCK
        )
        await self.service.handle_inbound(
            self._line_event("/airlines toggle CI", user="U-2")
        )
        self.assertEqual(
            self._last_line_message().text, AIRLINES_AT_LEAST_ONE_MESSAGE
        )
        self.assertIsNone(self._last_line_message().line_menu)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2").airlines, ("CI",)
        )

        await self.service.handle_inbound(
            self._line_event("/airlines reset", user="U-1")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        self.assertTrue(
            self._last_line_message().text.startswith(
                "已將航空公司清單重設為預設。\n目前航空公司："
            )
        )
        self.assertEqual(
            menu_buttons(self._line_payload()),
            expected_buttons,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2").airlines, ("CI",)
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC_A7_line_airlines_override_persists_across_restart_and_is_per_user(
        self,
    ) -> None:
        db_path = Path(self.temp_dir.name) / "airlines.sqlite3"
        store = NotificationStore(db_path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                self.settings,
                self.provider,
                TransportRouter({LINE_CHANNEL: line}),
                store,
                clock=lambda: CLOCK,
            )
            await service.handle_inbound(
                self._line_event("/airlines toggle JL", user="U-1")
            )
            await service.handle_inbound(
                self._line_event("/airlines toggle IT", user="U-2")
            )
            config_codes = tuple(sorted(self.settings.airlines))
            self.assertEqual(
                store.get_user_search_settings("line:U-1").airlines,
                tuple(code for code in config_codes if code != "JL"),
            )
            self.assertEqual(
                store.get_user_search_settings("line:U-2").airlines,
                tuple(code for code in config_codes if code != "IT"),
            )
        finally:
            store.close()

        reopened = NotificationStore(db_path)
        try:
            line = FakeLineClient()
            service = TravelBotService(
                self.settings,
                self.provider,
                TransportRouter({LINE_CHANNEL: line}),
                reopened,
                clock=lambda: CLOCK,
            )
            await service.handle_inbound(
                self._line_event("/airlines", user="U-1")
            )
            buttons = menu_buttons(
                _message_objects((line.replies[-1][1],))[0]
            )
            self.assertIn(("⬜ JL", "/airlines toggle JL"), buttons)
            self.assertIn(("✅ IT", "/airlines toggle IT"), buttons)
            criteria_u1 = service.effective_criteria(
                Recipient(LINE_CHANNEL, "U-1")
            )
            criteria_u2 = service.effective_criteria(
                Recipient(LINE_CHANNEL, "U-2")
            )
            self.assertNotIn("JL", criteria_u1.airlines)
            self.assertNotIn("IT", criteria_u2.airlines)
            self.assertIn("IT", criteria_u1.airlines)
            self.assertIn("JL", criteria_u2.airlines)
        finally:
            reopened.close()

    async def test_AC_A8_AC_A20_line_airlines_add_pending_normalization_duplicate_invalid_and_custom(
        self,
    ) -> None:
        config_codes = tuple(sorted(self.settings.airlines))
        await self.service.handle_inbound(self._line_event("/airlines add"))
        self.assertEqual(self._last_line_message().text, AIRLINES_ADD_PROMPT)
        self.assertEqual(
            self._line_payload()["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        await self.service.handle_inbound(self._line_event(" 9c "))
        self.assertTrue(
            self._last_line_message().text.startswith(
                "已新增航空公司 9C。\n目前航空公司："
            )
        )
        settings = self.store.get_user_search_settings("line:U-1")
        self.assertIn("9C", settings.airlines or ())
        self.assertEqual(
            set(settings.airlines or ()), set(config_codes) | {"9C"}
        )
        buttons = menu_buttons(self._line_payload())
        self.assertIn(("✅ 9C", "/airlines toggle 9C"), buttons)
        for code in config_codes:
            self.assertIn((f"✅ {code}", f"/airlines toggle {code}"), buttons)

        await self.service.handle_inbound(self._line_event("/airlines"))
        self.assertIn(
            ("✅ 9C", "/airlines toggle 9C"),
            menu_buttons(self._line_payload()),
        )
        await self.service.handle_inbound(
            self._line_event("/airlines toggle 9C")
        )
        settings = self.store.get_user_search_settings("line:U-1")
        self.assertNotIn("9C", settings.airlines or ())
        buttons = menu_buttons(self._line_payload())
        self.assertNotIn(("✅ 9C", "/airlines toggle 9C"), buttons)
        self.assertNotIn(("⬜ 9C", "/airlines toggle 9C"), buttons)

        # Duplicate codes are accepted without duplication.
        await self.service.handle_inbound(self._line_event("/airlines add"))
        await self.service.handle_inbound(self._line_event(" ci "))
        self.assertTrue(
            self._last_line_message().text.startswith(
                "航空公司 CI 已在清單中。"
            )
        )
        settings = self.store.get_user_search_settings("line:U-1")
        self.assertEqual(settings.airlines.count("CI"), 1)
        self.assertEqual(settings.airlines, config_codes)
        ci_buttons = [
            button
            for button in menu_buttons(self._line_payload())
            if button[1] == "/airlines toggle CI"
        ]
        self.assertEqual(len(ci_buttons), 1)

        # Invalid inputs report an error, clear pending and keep settings.
        baseline = settings
        for raw in ("C", "C1X", "!!"):
            with self.subTest(raw=raw):
                await self.service.handle_inbound(
                    self._line_event("/airlines add")
                )
                await self.service.handle_inbound(self._line_event(raw))
                self.assertEqual(
                    self._last_line_message().text,
                    "航空公司代碼需為 2 碼英數。",
                )
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"), baseline
                )
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(self._line_event("HO"))
                self.assertEqual(len(self.line.replies), reply_count)
                self.assertEqual(
                    self.store.get_user_search_settings("line:U-1"), baseline
                )

        # A custom-only list cannot remove its last airline.
        self.store.save_user_search_settings(
            "line:U-2", UserSearchSettings(airlines=("9C",)), CLOCK
        )
        await self.service.handle_inbound(
            self._line_event("/airlines toggle 9C", user="U-2")
        )
        self.assertEqual(
            self._last_line_message().text, AIRLINES_AT_LEAST_ONE_MESSAGE
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2").airlines, ("9C",)
        )
        await self.service.handle_inbound(
            self._line_event("/airlines reset", user="U-2")
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(),
        )
        self.assertNotIn(
            ("✅ 9C", "/airlines toggle 9C"),
            menu_buttons(self._line_payload()),
        )

    async def test_AC_A8_line_airlines_add_pending_slash_multi_user_and_restart(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/airlines add"))
        await self.service.handle_inbound(self._line_event("/airlines"))
        self.assertIn(
            ("✅ CI", "/airlines toggle CI"),
            menu_buttons(self._line_payload()),
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("9C"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(
            self._line_event("/airlines add", user="U-1")
        )
        await self.service.handle_inbound(self._line_event("HO", user="U-2"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(
            self._line_event("/airlines add", user="U-2")
        )
        await self.service.handle_inbound(self._line_event("9c", user="U-1"))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(),
        )
        await self.service.handle_inbound(self._line_event("ho", user="U-2"))
        u1_airlines = self.store.get_user_search_settings("line:U-1").airlines or ()
        u2_airlines = self.store.get_user_search_settings("line:U-2").airlines or ()
        self.assertIn("9C", u1_airlines)
        self.assertNotIn("HO", u1_airlines)
        self.assertIn("HO", u2_airlines)
        self.assertNotIn("9C", u2_airlines)

        await self.service.handle_inbound(
            self._line_event("/airlines add", user="U-1")
        )
        restarted_line = FakeLineClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({LINE_CHANNEL: restarted_line}),
            self.store,
            clock=lambda: CLOCK,
        )
        await restarted.handle_inbound(self._line_event("ZZ", user="U-1"))
        self.assertEqual(restarted_line.replies, [])
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            u1_airlines,
        )

        await self.service.handle_inbound(
            self._line_event("/airlines add", user="U-1")
        )
        await self.service.handle_inbound(self._line_event("/days"))
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("HO", user="U-1"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1").airlines,
            u1_airlines,
        )

    async def test_AC_A12_line_compose_paginates_without_failure_bubble_and_alt_text(
        self,
    ) -> None:
        cases = (
            (23, [5, 5, 5, 5]),
            (20, [5, 5, 5, 5]),
            (12, [5, 5, 2]),
            (7, [5, 2]),
            (5, [5]),
            (1, [1]),
        )
        for count, expected_sizes in cases:
            with self.subTest(count=count):
                offers = make_offers(count)
                outcome = SearchOutcome(
                    status="results",
                    offers=offers,
                    failed_dates=(date(2027, 2, 9),),
                )
                pages = compose_carousel(outcome)
                self.assertEqual(len(pages), len(expected_sizes))
                self.assertEqual(
                    [len(page.offers) for page in pages], expected_sizes
                )
                self.assertTrue(
                    all(isinstance(page, CarouselMessage) for page in pages)
                )
                flattened = tuple(
                    offer for page in pages for offer in page.offers
                )
                self.assertEqual(flattened, offers[:20])
                self.assertTrue(
                    all(len(page.offers) <= 5 for page in pages)
                )
                self.assertTrue(len(pages) <= 4)
                rendered = _message_objects(pages)
                self.assertEqual(len(rendered), len(expected_sizes))
                for page, payload, size in zip(pages, rendered, expected_sizes):
                    self.assertEqual(payload["type"], "flex")
                    lowest = min(
                        offer.total_price_twd for offer in page.offers
                    )
                    self.assertEqual(
                        payload["altText"],
                        f"{page.offers[0].origin} ⇄ "
                        f"{page.offers[0].destination} 低價機票提醒："
                        f"{size} 筆，最低 NT${lowest:,}",
                    )
                    self.assertNotIn("天", payload["altText"])
                    self.assertEqual(
                        payload["quickReply"]["items"],
                        expected_line_command_quick_reply_items(),
                    )
                    self.assertEqual(len(payload["quickReply"]["items"]), 7)
                    self.assertEqual(payload["contents"]["type"], "carousel")
                    self.assertEqual(
                        len(payload["contents"]["contents"]), size
                    )
                    content = message_text_content(page)
                    self.assertNotIn("部分日期查價失敗", content)
                    self.assertNotIn("⚠️", content)

    async def test_AC_A12_line_query_and_daily_push_split_messages_and_prompt_quick_reply(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/dates"))
        prompt_items = self._line_payload()["quickReply"]["items"]
        self.assertEqual(len(prompt_items), 8)
        self.assertTrue(len(prompt_items) <= 13)
        expected_items = expected_line_command_quick_reply_items()
        self.assertEqual(prompt_items[0], expected_items[0])
        self.assertEqual(
            prompt_items[1]["action"],
            {
                "type": "datetimepicker",
                "label": "選擇出發日期",
                "data": "line_settings:dates_start",
                "mode": "date",
                "max": "2100-12-30",
            },
        )
        self.assertEqual(prompt_items[2:], expected_items[1:])

        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(
                date_start=date(2027, 2, 8), date_end=date(2027, 2, 13)
            ),
            CLOCK,
        )
        offers = make_offers(
            20,
            departure_date=date(2027, 2, 8),
            return_date=date(2027, 2, 13),
        )
        self.provider.results = (
            make_date_result(
                date(2027, 2, 8),
                return_date=date(2027, 2, 13),
                offers=offers,
            ),
        )
        await self.service.handle_inbound(self._line_event("/query"))
        self.assertEqual(
            self._last_line_message().text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(len(self.line.push_requests), 1)
        pushed = self.line.push_requests[0][1]
        self.assertEqual(len(pushed), 4)
        self.assertEqual([len(message.offers) for message in pushed], [5] * 4)
        self.assertEqual(
            tuple(offer for message in pushed for offer in message.offers),
            offers[:20],
        )
        rendered = _message_objects(pushed)
        self.assertTrue(len(rendered) <= 5)
        for message, payload in zip(pushed, rendered):
            self.assertEqual(payload["type"], "flex")
            self.assertEqual(len(payload["contents"]["contents"]), 5)
            self.assertIn("：5 筆，最低 NT$", payload["altText"])
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )
            self.assertNotIn("天數", message_text_content(message))
            self.assertNotIn("部分日期查價失敗", message_text_content(message))

        self.store.save_notify_setting(
            "line:U-1", "09:00", CLOCK.date(), CLOCK
        )
        result = await self.service.run_daily_search(CLOCK)
        self.assertEqual(result.status, "notified")
        self.assertEqual(result.matches, 20)
        self.assertEqual(len(self.line.push_requests), 2)
        daily_pushed = self.line.push_requests[1][1]
        self.assertEqual(
            [len(message.offers) for message in daily_pushed], [5] * 4
        )
        self.assertEqual(
            tuple(offer for message in daily_pushed for offer in message.offers),
            offers[:20],
        )
        self.assertEqual(len(self.provider.plans), 1)

    async def test_AC_A19_expired_stored_dates_shift_and_persist(self) -> None:
        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2026, 12, 20),
                date_end=date(2026, 12, 25),
                airlines=("CI", "JL"),
            ),
            CLOCK,
        )
        await self.service.handle_inbound(self._line_event("/dates", user="U-1"))
        self.assertIn(
            "目前出發日期：2027-01-02（回程日期：2027-01-07）。",
            self._last_line_message().text,
        )
        shifted_u1 = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 1, 2),
            date_end=date(2027, 1, 7),
            airlines=("CI", "JL"),
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"), shifted_u1
        )

        restarted_line = FakeLineClient()
        restarted = TravelBotService(
            self.settings,
            self.provider,
            TransportRouter({LINE_CHANNEL: restarted_line}),
            self.store,
            clock=lambda: CLOCK,
        )
        await restarted.handle_inbound(self._line_event("/dates", user="U-1"))
        restarted_message = restarted_line.replies[-1][1]
        self.assertIsInstance(restarted_message, StatusMessage)
        self.assertIn(
            "目前出發日期：2027-01-02（回程日期：2027-01-07）。",
            restarted_message.text,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"), shifted_u1
        )

        self.store.save_user_search_settings(
            "line:U-2",
            UserSearchSettings(
                date_start=date(2026, 11, 20),
                date_end=date(2026, 11, 25),
            ),
            CLOCK,
        )
        self.provider.results = (
            make_date_result(
                date(2027, 1, 2),
                return_date=date(2027, 1, 7),
                offers=(
                    make_offer(
                        departure_date=date(2027, 1, 2),
                        return_date=date(2027, 1, 7),
                    ),
                ),
            ),
        )
        await self.service.handle_inbound(self._line_event("/query", user="U-2"))
        self.assertEqual(len(self.provider.plans), 1)
        plan = self.provider.plans[0]
        self.assertEqual(plan.date_start, date(2027, 1, 2))
        self.assertEqual(plan.date_end, date(2027, 1, 7))
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"),
            UserSearchSettings(
                date_start=date(2027, 1, 2),
                date_end=date(2027, 1, 7),
            ),
        )
        self.assertEqual(len(self.line.push_requests), 1)

    async def test_AC_A19_today_future_unset_and_single_day_dates(self) -> None:
        today_settings = UserSearchSettings(
            destination="KIX",
            date_start=date(2027, 1, 1),
            date_end=date(2027, 1, 5),
        )
        self.store.save_user_search_settings(
            "line:U-1", today_settings, CLOCK
        )
        await self.service.handle_inbound(self._line_event("/dates", user="U-1"))
        self.assertIn(
            "目前出發日期：2027-01-01（回程日期：2027-01-05）。",
            self._last_line_message().text,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"), today_settings
        )

        future_settings = UserSearchSettings(
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
        )
        self.store.save_user_search_settings(
            "line:U-2", future_settings, CLOCK
        )
        await self.service.handle_inbound(self._line_event("/dates", user="U-2"))
        self.assertIn(
            "目前出發日期：2027-02-08（回程日期：2027-02-13）。",
            self._last_line_message().text,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2"), future_settings
        )

        await self.service.handle_inbound(self._line_event("/dates", user="U-3"))
        self.assertIn(
            "目前出發日期：2027-01-02（回程日期：2027-01-09）。",
            self._last_line_message().text,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-3"),
            UserSearchSettings(),
        )

        self.store.save_user_search_settings(
            "line:U-4",
            UserSearchSettings(
                date_start=date(2026, 12, 31),
                date_end=date(2026, 12, 31),
            ),
            CLOCK,
        )
        await self.service.handle_inbound(self._line_event("/dates", user="U-4"))
        self.assertIn(
            "目前出發日期：2027-01-02（回程日期：2027-01-02）。",
            self._last_line_message().text,
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-4"),
            UserSearchSettings(
                date_start=date(2027, 1, 2),
                date_end=date(2027, 1, 2),
            ),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)

    async def test_AC_A19_shifted_dates_persist_across_sqlite_reopen(self) -> None:
        db_path = Path(self.temp_dir.name) / "ac19.sqlite3"
        store = NotificationStore(db_path)
        try:
            store.save_user_search_settings(
                "line:U-1",
                UserSearchSettings(
                    date_start=date(2026, 11, 20),
                    date_end=date(2026, 11, 25),
                ),
                CLOCK,
            )
            line = FakeLineClient()
            service = TravelBotService(
                self.settings,
                self.provider,
                TransportRouter({LINE_CHANNEL: line}),
                store,
                clock=lambda: CLOCK,
            )
            await service.handle_inbound(
                self._line_event("/dates", user="U-1")
            )
            self.assertIn(
                "目前出發日期：2027-01-02（回程日期：2027-01-07）。",
                line.replies[-1][1].text,
            )
        finally:
            store.close()

        reopened = NotificationStore(db_path)
        try:
            self.assertEqual(
                reopened.get_user_search_settings("line:U-1"),
                UserSearchSettings(
                    date_start=date(2027, 1, 2),
                    date_end=date(2027, 1, 7),
                ),
            )
            line = FakeLineClient()
            service = TravelBotService(
                self.settings,
                self.provider,
                TransportRouter({LINE_CHANNEL: line}),
                reopened,
                clock=lambda: CLOCK,
            )
            await service.handle_inbound(
                self._line_event("/dates", user="U-1")
            )
            self.assertIn(
                "目前出發日期：2027-01-02（回程日期：2027-01-07）。",
                line.replies[-1][1].text,
            )
        finally:
            reopened.close()


    async def test_AC_B2_B3_line_notify_lifecycle_invalid_and_no_pending(
        self,
    ) -> None:
        await self.service.handle_inbound(self._line_event("/notify"))
        self.assertEqual(
            self._last_line_message().text, "目前每日推播：關閉"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self._line_payload()["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        self.assertEqual(len(self._line_payload()["quickReply"]["items"]), 7)

        invalid_values = (
            "9:00",
            "24:00",
            "23:60",
            "09:00:00",
            "0900",
            "09：00",
            "abc",
            "on",
            "OFF",
            "09:00 extra",
            "off extra",
        )
        for value in invalid_values:
            with self.subTest(value=value):
                reply_count = len(self.line.replies)
                await self.service.handle_inbound(
                    self._line_event(f"/notify {value}")
                )
                self.assertEqual(len(self.line.replies), reply_count + 1)
                self.assertEqual(
                    self._last_line_message().text, NOTIFY_USAGE_MESSAGE
                )
                self.assertNotIn("已開啟", self._last_line_message().text)
                self.assertEqual(
                    self.store.get_notify_setting("line:U-1"),
                    UserNotifySettings(),
                )

        await self.service.handle_inbound(
            self._line_event("/notify 09:00")
        )
        self.assertEqual(
            self._last_line_message().text,
            "已開啟每日推播：每日 09:00。",
        )
        saved_0930 = UserNotifySettings(
            enabled=True,
            daily_time="09:00",
            start_date=date(2027, 1, 2),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1"), saved_0930
        )
        await self.service.handle_inbound(self._line_event("/notify"))
        self.assertEqual(
            self._last_line_message().text,
            "目前每日推播：開啟（每日 09:00）",
        )
        for value in ("24:00", "off extra", "9:00"):
            with self.subTest(enabled_invalid=value):
                await self.service.handle_inbound(
                    self._line_event(f"/notify {value}")
                )
                self.assertEqual(
                    self._last_line_message().text, NOTIFY_USAGE_MESSAGE
                )
                self.assertEqual(
                    self.store.get_notify_setting("line:U-1"), saved_0930
                )

        await self.service.handle_inbound(self._line_event("/notify off"))
        self.assertEqual(
            self._last_line_message().text, "已關閉每日推播。"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(),
        )
        await self.service.handle_inbound(self._line_event("/notify"))
        self.assertEqual(
            self._last_line_message().text, "目前每日推播：關閉"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("10:00"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(),
        )

        # A slash cancels an existing pending prompt before handling /notify.
        await self.service.handle_inbound(
            self._line_event("/airlines add")
        )
        self.assertEqual(
            self._last_line_message().text, AIRLINES_ADD_PROMPT
        )
        await self.service.handle_inbound(self._line_event("/notify"))
        self.assertEqual(
            self._last_line_message().text, "目前每日推播：關閉"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("9C"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertIn(
            "出發日期：2027-02-08。", self._last_line_message().text
        )
        await self.service.handle_inbound(
            self._line_event("/notify 09:00")
        )
        self.assertEqual(
            self._last_line_message().text,
            "已開啟每日推播：每日 09:00。",
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-21"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )

        await self.service.handle_inbound(self._line_event("/dates"))
        await self.service.handle_inbound(self._line_event("/notify off"))
        self.assertEqual(
            self._last_line_message().text, "已關閉每日推播。"
        )
        reply_count = len(self.line.replies)
        await self.service.handle_inbound(self._line_event("2027-02-08"))
        self.assertEqual(len(self.line.replies), reply_count)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(),
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)
        self.assertEqual(self.store.recent_search_count(CLOCK, 60), 0)

    async def test_AC_B2_line_and_telegram_notify_settings_are_independent(
        self,
    ) -> None:
        await self.service.handle_inbound(
            self._line_event("/notify 09:00", user="U-1")
        )
        await self.service.handle_inbound(
            self._line_event("/notify 07:30", user="123")
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify 21:30", chat_id="123")
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify 06:00", chat_id="456")
        )

        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(
                enabled=True,
                daily_time="09:00",
                start_date=date(2027, 1, 2),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="07:30",
                start_date=date(2027, 1, 2),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(
                enabled=True,
                daily_time="21:30",
                start_date=date(2027, 1, 1),
            ),
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:456"),
            UserNotifySettings(
                enabled=True,
                daily_time="06:00",
                start_date=date(2027, 1, 2),
            ),
        )

        await self.service.handle_inbound(
            self._line_event("/notify", user="U-1")
        )
        self.assertEqual(
            self._last_line_message().text,
            "目前每日推播：開啟（每日 09:00）",
        )
        await self.service.handle_inbound(
            self._line_event("/notify", user="123")
        )
        self.assertEqual(
            self._last_line_message().text,
            "目前每日推播：開啟（每日 07:30）",
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify", chat_id="123")
        )
        self.assertEqual(
            self.telegram.replies[-1][1].text,
            "目前每日推播：開啟（每日 21:30）",
        )
        await self.service.handle_inbound(
            self._telegram_event("/notify", chat_id="456")
        )
        self.assertEqual(
            self.telegram.replies[-1][1].text,
            "目前每日推播：開啟（每日 06:00）",
        )

        await self.service.handle_inbound(
            self._telegram_event("/notify off", chat_id="123")
        )
        self.assertEqual(
            self.store.get_notify_setting("telegram:123"),
            UserNotifySettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:123").daily_time, "07:30"
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1").daily_time, "09:00"
        )
        self.assertEqual(self.provider.plans, [])
        self.assertEqual(self.store.search_count(CLOCK.date()), 0)
        self.assertEqual(self.store.recent_search_count(CLOCK, 60), 0)

    async def test_AC_B6_line_reset_clears_notify_search_and_today_state_only_for_user(
        self,
    ) -> None:
        self.store.save_user_search_settings(
            "line:U-1",
            UserSearchSettings(
                destination="KIX",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("CI",),
            ),
            CLOCK,
        )
        self.store.save_notify_setting(
            "line:U-1", "09:00", CLOCK.date(), CLOCK
        )
        await self.service.handle_inbound(
            self._line_event("/notify", user="U-1")
        )
        self.assertEqual(
            self._last_line_message().text,
            "目前每日推播：開啟（每日 09:00）",
        )
        self.store.save_user_search_settings(
            "line:U-2",
            UserSearchSettings(
                destination="NRT",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
            ),
            CLOCK,
        )
        self.store.save_notify_setting(
            "line:U-2", "21:30", CLOCK.date(), CLOCK
        )
        await self.service.handle_inbound(
            self._line_event("/notify", user="U-2")
        )

        result = await self.service.run_daily_search(CLOCK)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [recipient for recipient, _ in self.line.push_requests], ["U-1"]
        )
        self.assertEqual(
            self.store.get_daily_push_state("line:U-1", CLOCK.date()),
            "notified",
        )
        self.assertEqual(len(self.provider.plans), 1)

        await self.service.handle_inbound(
            self._line_event("/reset", user="U-1")
        )
        reset_text = self._last_line_message().text
        self.assertIn("已重設個人設定", reset_text)
        self.assertIn("目的地：FUK", reset_text)
        self.assertIn("出發日期：2027-01-02", reset_text)
        self.assertIn("回程日期：2027-01-09", reset_text)
        self.assertIn("每日推播：已關閉", reset_text)
        self.assertNotIn("開啟", reset_text)
        self.assertNotIn("天數", reset_text)
        self.assertEqual(
            self.store.get_user_search_settings("line:U-1"),
            UserSearchSettings(),
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-1"),
            UserNotifySettings(),
        )
        self.assertIsNone(
            self.store.get_daily_push_state("line:U-1", CLOCK.date())
        )
        self.assertEqual(
            self.store.get_user_search_settings("line:U-2").destination,
            "NRT",
        )
        self.assertEqual(
            self.store.get_notify_setting("line:U-2").daily_time, "21:30"
        )
        await self.service.handle_inbound(self._line_event("/notify"))
        self.assertEqual(
            self._last_line_message().text, "目前每日推播：關閉"
        )
        again = await self.service.run_daily_search(CLOCK)
        self.assertEqual(again.status, "no_due_users")
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(len(self.line.push_requests), 1)


class LinePostbackNormalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = make_settings(Path(self.temp_dir.name))
        self.store = NotificationStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def _event(self, **overrides: object) -> dict:
        event: dict[str, object] = {
            "type": "postback",
            "webhookEventId": "postback-1",
            "replyToken": "reply-1",
            "source": {"type": "user", "userId": "U-allowed"},
            "postback": {
                "data": "line_settings:dates_start",
                "params": {"date": "2027-02-08"},
            },
        }
        event.update(overrides)
        return event

    def test_valid_postback_normalizes_and_dedupes_webhook_event_id(self) -> None:
        event = self._event()
        inbound = _line_event_to_inbound(event, self.settings, self.store)
        self.assertIsNotNone(inbound)
        assert inbound is not None
        self.assertEqual(inbound.kind, "postback")
        self.assertEqual(inbound.recipient, Recipient(LINE_CHANNEL, "U-allowed"))
        self.assertEqual(inbound.target.channel, LINE_CHANNEL)
        self.assertEqual(inbound.target.key, "reply-1")
        self.assertEqual(inbound.postback_data, "line_settings:dates_start")
        self.assertEqual(inbound.postback_date, date(2027, 2, 8))
        self.assertIsNone(
            _line_event_to_inbound(event, self.settings, self.store)
        )

    def test_AC14_any_user_postback_is_accepted_and_invalid_ones_ignored(
        self,
    ) -> None:
        accepted_other = self._event(
            webhookEventId="other-user",
            source={"type": "user", "userId": "U-other"},
        )
        inbound_other = _line_event_to_inbound(
            accepted_other, self.settings, self.store
        )
        self.assertIsNotNone(inbound_other)
        assert inbound_other is not None
        self.assertEqual(inbound_other.recipient, Recipient(LINE_CHANNEL, "U-other"))
        self.assertEqual(inbound_other.kind, "postback")

        missing_event_id = self._event(webhookEventId="missing-event-id")
        missing_event_id.pop("webhookEventId")
        missing_user_id = self._event(
            webhookEventId="missing-user-id",
            source={"type": "user"},
        )
        blank_user_id = self._event(
            webhookEventId="blank-user-id",
            source={"type": "user", "userId": "   "},
        )
        invalid_events = (
            missing_user_id,
            blank_user_id,
            self._event(
                webhookEventId="group-source",
                source={"type": "group", "groupId": "G-1", "userId": "U-allowed"},
            ),
            missing_event_id,
            self._event(
                webhookEventId="missing-reply-token", replyToken=""
            ),
            self._event(
                webhookEventId="missing-data",
                postback={"params": {"date": "2027-02-08"}},
            ),
            self._event(
                webhookEventId="blank-data",
                postback={"data": "", "params": {"date": "2027-02-08"}},
            ),
            self._event(
                webhookEventId="missing-params",
                postback={"data": "line_settings:dates_start"},
            ),
            self._event(
                webhookEventId="missing-date",
                postback={"data": "line_settings:dates_start", "params": {}},
            ),
            self._event(
                webhookEventId="bad-format",
                postback={
                    "data": "line_settings:dates_start",
                    "params": {"date": "2027/02/08"},
                },
            ),
            self._event(
                webhookEventId="bad-calendar",
                postback={
                    "data": "line_settings:dates_start",
                    "params": {"date": "2027-02-30"},
                },
            ),
        )
        for event in invalid_events:
            with self.subTest(event=event):
                self.assertIsNone(
                    _line_event_to_inbound(event, self.settings, self.store)
                )

        valid_later = self._event(
            webhookEventId="valid-later",
            postback={
                "data": "line_settings:dates_end",
                "params": {"date": "2027-02-21"},
            },
        )
        inbound = _line_event_to_inbound(valid_later, self.settings, self.store)
        self.assertIsNotNone(inbound)
        assert inbound is not None
        self.assertEqual(inbound.postback_date, date(2027, 2, 21))

    def test_blank_text_message_is_ignored_during_normalization(self) -> None:
        event = {
            "type": "message",
            "webhookEventId": "blank-message",
            "replyToken": "reply-blank",
            "source": {"type": "user", "userId": "U-allowed"},
            "message": {"id": "blank-message", "type": "text", "text": "   "},
        }
        self.assertIsNone(
            _line_event_to_inbound(event, self.settings, self.store)
        )


class LineTelegramIsolationTests(unittest.TestCase):
    def test_telegram_status_payload_ignores_line_date_picker(self) -> None:
        message = StatusMessage(
            "請選擇開始日期",
            line_date_picker=LineDatePickerAction(
                label="選擇開始日期", data="line_settings:dates_start"
            ),
        )
        payload = message_payloads((message,))[0]
        self.assertEqual(payload, {"text": "請選擇開始日期"})
        self.assertNotIn("quickReply", payload)
        self.assertNotIn("datetimepicker", payload)


if __name__ == "__main__":
    unittest.main()
