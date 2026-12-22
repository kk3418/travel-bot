from __future__ import annotations

import base64
import hashlib
import hmac
import json
import unittest
import unittest.mock
from datetime import date

import httpx

from travelbot.bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL, ReplyTarget
from travelbot.bot.commands import (
    LINE_VOCABULARY,
    NOTIFY_USAGE_MESSAGE,
    TELEGRAM_VOCABULARY,
    CommandError,
    parse_slash_command,
)
from travelbot.bot.line import (
    HttpLineClient,
    LineApiError,
    _line_alt_text,
    _line_text,
    _message_objects,
    carousel_alt_text,
    compose_carousel,
    flex_payload_fits,
    verify_signature,
)
from travelbot.bot.message import (
    CarouselMessage,
    LineDatePickerAction,
    LineMenu,
    StatusMessage,
)
from travelbot.models import SearchOutcome

from tests.helpers import (
    expected_line_command_quick_reply_items,
    make_offer,
)

EMPTY_CAROUSEL = {"type": "carousel", "contents": []}


class LineSignatureTests(unittest.TestCase):
    def test_verifies_signature_over_exact_body_bytes(self) -> None:
        secret = "local-test-secret"
        body = b'{"events":[{"text":"\xe6\x9f\xa5\xe8\xa9\xa2"}]}'
        signature = base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()
        ).decode()
        self.assertTrue(verify_signature(body, signature, secret))
        self.assertFalse(verify_signature(body + b" ", signature, secret))

    def test_missing_secret_or_signature_fails_closed(self) -> None:
        self.assertFalse(verify_signature(b"{}", "signature", ""))
        self.assertFalse(verify_signature(b"{}", "", "secret"))


class LineApiClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_and_push_use_expected_line_contract(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        await client.reply(ReplyTarget("reply-token"), (StatusMessage("查詢中"),))
        await client.push("U-recipient", (StatusMessage("票價通知"),))
        await client.close()

        self.assertEqual(requests[0].url.path, "/v2/bot/message/reply")
        self.assertEqual(requests[1].url.path, "/v2/bot/message/push")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer test-token")
        reply_payload = json.loads(requests[0].read())
        push_payload = json.loads(requests[1].read())
        self.assertEqual(reply_payload["replyToken"], "reply-token")
        self.assertEqual(push_payload["to"], "U-recipient")
        self.assertEqual(reply_payload["messages"][0]["text"], "查詢中")
        self.assertEqual(push_payload["messages"][0]["text"], "票價通知")
        for payload in (reply_payload, push_payload):
            quick_reply = payload["messages"][0]["quickReply"]
            self.assertEqual(
                quick_reply["items"],
                expected_line_command_quick_reply_items(),
            )

    async def test_batch_request_accepts_five_message_objects(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        await client.push(
            "U-recipient",
            tuple(StatusMessage(f"offer {n}") for n in range(5)),
        )
        await client.close()
        self.assertEqual(requests[0].url.path, "/v2/bot/message/push")
        self.assertEqual(len(json.loads(requests[0].read())["messages"]), 5)

    async def test_batch_request_rejects_more_than_five_messages(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        with self.assertRaises(LineApiError):
            await client.push(
                "U-recipient",
                tuple(StatusMessage(f"offer {n}") for n in range(6)),
            )
        await client.close()
        self.assertEqual(requests, [])

    async def test_flex_message_serializes_alt_text_and_carousel_contents(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        offer = make_offer()
        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        await client.push(
            "U-recipient", (CarouselMessage(offers=(offer,)),)
        )
        await client.close()
        payload = json.loads(requests[0].read())
        self.assertEqual(payload["messages"][0]["type"], "flex")
        self.assertEqual(
            payload["messages"][0]["altText"],
            "TPE ⇄ FUK 低價機票提醒：1 筆，最低 NT$16,780",
        )
        self.assertEqual(
            payload["messages"][0]["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )

    async def test_line_api_error_is_reported(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="rate limited")

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        with self.assertRaises(LineApiError):
            await client.reply(ReplyTarget("reply-token"), (StatusMessage("測試"),))
        await client.close()

    async def test_overlong_line_text_is_rejected_not_silently_truncated(self) -> None:
        client = HttpLineClient(
            "test-token",
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        )
        with self.assertRaises(LineApiError):
            await client.reply(ReplyTarget("reply-token"), (StatusMessage("x" * 5001),))
        await client.close()

    async def test_line_text_limit_counts_utf16_code_units(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        with self.assertRaises(LineApiError):
            await client.reply(ReplyTarget("reply-token"), (StatusMessage("🍎" * 2501),))
        await client.close()
        self.assertEqual(requests, [])


class LineRenderLimitTests(unittest.TestCase):
    """The render-time fail-closed checks that normal composition never hits."""

    def test_overlong_alt_text_is_rejected(self) -> None:
        with self.assertRaises(LineApiError):
            _line_alt_text("x" * 1501)

    def test_overlong_text_is_rejected(self) -> None:
        with self.assertRaises(LineApiError):
            _line_text("x" * 5001)

    def test_oversized_flex_json_is_rejected(self) -> None:
        oversized = {
            "type": "carousel",
            "contents": [
                {
                    "type": "bubble",
                    "body": {
                        "type": "box",
                        "layout": "vertical",
                        "contents": [
                            {"type": "text", "text": "x" * 2048, "wrap": True}
                        ],
                    },
                }
                for _ in range(30)
            ],
        }
        self.assertFalse(flex_payload_fits(oversized))


class LineDatePickerRenderTests(unittest.TestCase):
    def _render(self, action: LineDatePickerAction) -> dict:
        return _message_objects(
            (
                StatusMessage(
                    "目前搜索日期：2027-02-01～2027-02-14（共 14 天）。\n"
                    "請選擇或回覆開始日期（YYYY-MM-DD）。",
                    line_date_picker=action,
                ),
            )
        )[0]

    def test_start_date_picker_places_datetimepicker_second(
        self,
    ) -> None:
        payload = self._render(
            LineDatePickerAction(
                label="選擇開始日期",
                data="line_settings:dates_start",
            )
        )
        self.assertEqual(payload["type"], "text")
        items = payload["quickReply"]["items"]
        self.assertEqual(len(items), 8)
        self.assertLessEqual(len(items), 13)
        expected_items = expected_line_command_quick_reply_items()
        expected_items.insert(
            1,
            {
                "type": "action",
                "action": {
                    "type": "datetimepicker",
                    "label": "選擇開始日期",
                    "data": "line_settings:dates_start",
                    "mode": "date",
                },
            },
        )
        self.assertEqual(items, expected_items)
        self.assertEqual(
            (items[0]["action"]["label"], items[1]["action"]["type"]),
            ("指令說明", "datetimepicker"),
        )

    def test_end_date_picker_serializes_initial_min_and_max_dates(self) -> None:
        payload = self._render(
            LineDatePickerAction(
                label="選擇結束日期",
                data="line_settings:dates_end",
                initial=date(2027, 2, 8),
                min_date=date(2027, 2, 8),
                max_date=date(2027, 2, 21),
            )
        )
        items = payload["quickReply"]["items"]
        self.assertEqual(len(items), 8)
        self.assertLessEqual(len(items), 13)
        expected_items = expected_line_command_quick_reply_items()
        expected_items.insert(
            1,
            {
                "type": "action",
                "action": {
                    "type": "datetimepicker",
                    "label": "選擇結束日期",
                    "data": "line_settings:dates_end",
                    "mode": "date",
                    "initial": "2027-02-08",
                    "min": "2027-02-08",
                    "max": "2027-02-21",
                },
            },
        )
        self.assertEqual(items, expected_items)
        self.assertEqual(items[0]["action"]["label"], "指令說明")
        self.assertEqual(items[1]["action"]["type"], "datetimepicker")
        action = items[1]["action"]
        self.assertEqual(
            action,
            {
                "type": "datetimepicker",
                "label": "選擇結束日期",
                "data": "line_settings:dates_end",
                "mode": "date",
                "initial": "2027-02-08",
                "min": "2027-02-08",
                "max": "2027-02-21",
            },
        )

    def test_invalid_line_date_picker_actions_fail_closed(self) -> None:
        invalid_actions = (
            LineDatePickerAction(label="", data="data"),
            LineDatePickerAction(label="選" * 21, data="data"),
            LineDatePickerAction(label="選擇日期", data=""),
            LineDatePickerAction(label="選擇日期", data="x" * 301),
            LineDatePickerAction(label="選擇日期", data="data", mode="datetime"),
            LineDatePickerAction(
                label="選擇日期",
                data="data",
                min_date=date(1899, 12, 31),
            ),
            LineDatePickerAction(
                label="選擇日期",
                data="data",
                max_date=date(2101, 1, 1),
            ),
            LineDatePickerAction(
                label="選擇日期",
                data="data",
                min_date=date(2027, 2, 10),
                max_date=date(2027, 2, 10),
            ),
            LineDatePickerAction(
                label="選擇日期",
                data="data",
                min_date=date(2027, 2, 11),
                max_date=date(2027, 2, 10),
            ),
            LineDatePickerAction(
                label="選擇日期",
                data="data",
                initial=date(2027, 2, 7),
                min_date=date(2027, 2, 8),
            ),
            LineDatePickerAction(
                label="選擇日期",
                data="data",
                initial=date(2027, 2, 22),
                max_date=date(2027, 2, 21),
            ),
        )
        for action in invalid_actions:
            with self.subTest(action=action):
                with self.assertRaises(LineApiError):
                    self._render(action)

    def test_status_message_without_picker_has_all_command_buttons(self) -> None:
        payload = _message_objects((StatusMessage("查詢中"),))[0]
        items = payload["quickReply"]["items"]
        self.assertEqual(items, expected_line_command_quick_reply_items())
        self.assertEqual(len(items), 7)
        self.assertLessEqual(len(items), 13)

    def test_AC_B10_quick_reply_has_seven_buttons_with_notify_in_order(self) -> None:
        payload = _message_objects((StatusMessage("查詢中"),))[0]
        items = payload["quickReply"]["items"]
        self.assertEqual(len(items), 7)
        self.assertEqual(
            [
                (item["action"]["label"], item["action"]["text"])
                for item in items
            ],
            [
                ("指令說明", "/help"),
                ("立即查詢", "/query"),
                ("日期", "/dates"),
                ("目的地", "/destination"),
                ("航空", "/airlines"),
                ("推播", "/notify"),
                ("重設", "/reset"),
            ],
        )
        self.assertIn(
            {
                "type": "action",
                "action": {
                    "type": "message",
                    "label": "推播",
                    "text": "/notify",
                },
            },
            items,
        )
        notify_index = next(
            index
            for index, item in enumerate(items)
            if item["action"]["text"] == "/notify"
        )
        dates_index = next(
            index
            for index, item in enumerate(items)
            if item["action"]["text"] == "/dates"
        )
        reset_index = next(
            index
            for index, item in enumerate(items)
            if item["action"]["text"] == "/reset"
        )
        self.assertEqual(
            (dates_index, notify_index, reset_index), (2, 5, 6)
        )


class LineNotifyCommandParsingTests(unittest.TestCase):
    def test_AC_B2_line_notify_commands_parse_to_expected_actions(self) -> None:
        self.assertEqual(
            parse_slash_command("/notify", channel=LINE_CHANNEL).action,
            "get_notify",
        )
        for value in ("00:00", "08:00", "09:05", "21:30", "23:59"):
            with self.subTest(value=value):
                command = parse_slash_command(
                    f"/notify {value}", channel=LINE_CHANNEL
                )
                self.assertEqual(command.action, "set_notify")
                self.assertEqual(command.notify_time, value)
        off = parse_slash_command("/notify off", channel=LINE_CHANNEL)
        self.assertEqual(off.action, "disable_notify")
        # Cross-channel parity: LINE and Telegram share the notify usage
        # copy; keep this as an explicit contract so a future split fails
        # here instead of silently diverging.
        self.assertEqual(
            LINE_VOCABULARY.notify_usage, TELEGRAM_VOCABULARY.notify_usage
        )

        telegram_command = parse_slash_command(
            "/notify@mybot 09:00", channel=TELEGRAM_CHANNEL
        )
        self.assertEqual(telegram_command.action, "set_notify")
        self.assertEqual(telegram_command.notify_time, "09:00")
        telegram_status = parse_slash_command(
            "/notify@mybot", channel=TELEGRAM_CHANNEL
        )
        self.assertEqual(telegram_status.action, "get_notify")
        telegram_off = parse_slash_command(
            "/notify@mybot off", channel=TELEGRAM_CHANNEL
        )
        self.assertEqual(telegram_off.action, "disable_notify")

    def test_AC_B3_line_invalid_notify_commands_reply_usage(self) -> None:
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
                with self.assertRaises(CommandError) as context:
                    parse_slash_command(
                        f"/notify {value}", channel=LINE_CHANNEL
                    )
                self.assertEqual(str(context.exception), NOTIFY_USAGE_MESSAGE)
                self.assertNotIn("已開啟", str(context.exception))


class LineResultCompositionTests(unittest.TestCase):
    def _offers(self, count: int):
        return tuple(
            make_offer(total_price_twd=15000 + index)
            for index in range(count)
        )

    def test_AC12_twenty_offers_split_into_four_messages_of_five(self) -> None:
        outcome = SearchOutcome(
            status="results",
            offers=self._offers(20),
        )
        messages = compose_carousel(outcome)
        self.assertEqual(len(messages), 4)
        self.assertTrue(all(isinstance(m, CarouselMessage) for m in messages))
        self.assertEqual([len(m.offers) for m in messages], [5, 5, 5, 5])
        rendered = _message_objects(messages)
        self.assertEqual(len(rendered), 4)
        for payload, message in zip(rendered, messages):
            self.assertEqual(payload["type"], "flex")
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_command_quick_reply_items(),
            )
            self.assertIn(
                f"{len(message.offers)} 筆",
                payload["altText"],
            )
            self.assertNotIn("天", payload["altText"])

    def test_AC12_twelve_seven_and_five_offer_splits(self) -> None:
        cases = ((12, [5, 5, 2]), (7, [5, 2]), (5, [5]), (1, [1]))
        for count, expected in cases:
            with self.subTest(count=count):
                messages = compose_carousel(
                    SearchOutcome(status="results", offers=self._offers(count))
                )
                self.assertEqual([len(m.offers) for m in messages], expected)
                self.assertLessEqual(len(messages), 4)

    def test_AC11_twenty_three_offers_select_only_cheapest_twenty(self) -> None:
        offers = tuple(
            make_offer(total_price_twd=20000 - index)
            for index in range(23)
        )
        outcome = SearchOutcome(status="results", offers=offers[:20])
        messages = compose_carousel(outcome)
        flat = [offer for message in messages for offer in message.offers]
        self.assertEqual(len(flat), 20)
        self.assertEqual(flat[0].total_price_twd, 20000)
        self.assertEqual(flat[-1].total_price_twd, 19981)

    def test_AC14_failed_dates_do_not_add_warning_bubble(self) -> None:
        messages = compose_carousel(
            SearchOutcome(
                status="results",
                offers=self._offers(2),
                failed_dates=(date(2027, 2, 8),),
            )
        )
        self.assertEqual(len(messages), 1)
        payload = _message_objects(messages)[0]
        self.assertEqual(len(payload["contents"]["contents"]), 2)
        rendered_text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("部分日期查價失敗", rendered_text)
        self.assertNotIn("⚠️", rendered_text)

    def test_all_oversized_offers_return_existing_warning(self) -> None:
        oversized = tuple(
            make_offer(booking_url="https://x/" + "a" * 10001)
            for _ in range(2)
        )
        messages = compose_carousel(
            SearchOutcome(status="results", offers=oversized)
        )
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], StatusMessage)
        self.assertIn("已略過", messages[0].text)

    def test_flex_degradation_keeps_cheapest_first_prefix(self) -> None:
        # Simulate a payload budget that only fits one bubble: the first
        # page pops four offers from the tail, pagination stops there, and
        # the result is one message holding the cheapest offer while the
        # 19 dropped offers are counted in the warning log.
        outcome = SearchOutcome(status="results", offers=self._offers(20))
        with unittest.mock.patch(
            "travelbot.bot.line.flex_payload_fits",
            side_effect=lambda payload: len(payload["contents"]) <= 1,
        ), self.assertLogs("travelbot.bot.line", level="WARNING") as logs:
            messages = compose_carousel(outcome)
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        self.assertEqual(
            messages[0].offers, (self._offers(20)[0],)
        )
        self.assertIn("Skipped 19 offers", logs.output[0])


class LineMenuRenderingTests(unittest.TestCase):
    def test_airlines_menu_renders_flex_buttons_and_command_quick_reply(self) -> None:
        message = StatusMessage(
            "目前航空公司：BR、CI",
            line_menu=LineMenu(
                title="航空公司設定",
                body="目前航空公司：BR、CI",
                buttons=(
                    ("✅ BR", "/airlines toggle BR"),
                    ("⬜ CI", "/airlines toggle CI"),
                    ("新增代碼", "/airlines add"),
                    ("重設", "/airlines reset"),
                ),
            ),
        )
        payload = _message_objects((message,))[0]
        self.assertEqual(payload["type"], "flex")
        self.assertIn("目前航空公司", payload["altText"])
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_command_quick_reply_items(),
        )
        buttons = [
            node
            for node in payload["contents"]["body"]["contents"]
            if node.get("type") == "button"
        ]
        self.assertEqual(len(buttons), 4)
        self.assertEqual(
            [button["action"]["text"] for button in buttons],
            [
                "/airlines toggle BR",
                "/airlines toggle CI",
                "/airlines add",
                "/airlines reset",
            ],
        )
        self.assertEqual(buttons[0]["action"]["label"], "✅ BR")

    def test_carousel_alt_text_reports_offers_not_days(self) -> None:
        text = carousel_alt_text(
            (make_offer(total_price_twd=16780), make_offer(total_price_twd=15000))
        )
        self.assertEqual(
            text, "TPE ⇄ FUK 低價機票提醒：2 筆，最低 NT$15,000"
        )


if __name__ == "__main__":
    unittest.main()
