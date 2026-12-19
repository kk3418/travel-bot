from __future__ import annotations

import base64
import hashlib
import hmac
import json
import unittest
from datetime import date

import httpx

from travelbot.bot.base import ReplyTarget
from travelbot.bot.line import (
    HttpLineClient,
    LineApiError,
    _line_alt_text,
    _line_text,
    _message_objects,
    flex_payload_fits,
    verify_signature,
)
from travelbot.bot.message import (
    CarouselMessage,
    LineDatePickerAction,
    StatusMessage,
)

from tests.helpers import FakeLineClient, make_offer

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
                [
                    {
                        "type": "action",
                        "action": {
                            "type": "message",
                            "label": "立即查詢",
                            "text": "/查詢",
                        },
                    }
                ],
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
            "TPE ⇄ FUK 低價機票提醒：1 天，最低 NT$16,780",
        )
        self.assertEqual(
            payload["messages"][0]["quickReply"]["items"][0]["action"]["text"],
            "/查詢",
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

    def test_start_date_picker_appends_datetimepicker_quick_reply_action(
        self,
    ) -> None:
        payload = self._render(
            LineDatePickerAction(
                label="選擇開始日期",
                data="line_settings:dates_start",
            )
        )
        self.assertEqual(payload["type"], "text")
        self.assertEqual(
            payload["quickReply"]["items"],
            [
                {
                    "type": "action",
                    "action": {
                        "type": "message",
                        "label": "立即查詢",
                        "text": "/查詢",
                    },
                },
                {
                    "type": "action",
                    "action": {
                        "type": "datetimepicker",
                        "label": "選擇開始日期",
                        "data": "line_settings:dates_start",
                        "mode": "date",
                    },
                },
            ],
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
        action = payload["quickReply"]["items"][1]["action"]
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

    def test_status_message_without_picker_keeps_existing_quick_reply(self) -> None:
        payload = _message_objects((StatusMessage("查詢中"),))[0]
        self.assertEqual(
            payload["quickReply"]["items"],
            [
                {
                    "type": "action",
                    "action": {
                        "type": "message",
                        "label": "立即查詢",
                        "text": "/查詢",
                    },
                }
            ],
        )


class FakeLineClientLimitTests(unittest.IsolatedAsyncioTestCase):
    """The test fake must reject what the real LINE client rejects, so
    service-level tests cannot deliver messages LINE would bounce."""

    async def test_fake_rejects_overlong_alt_text_and_extra_messages(self) -> None:
        fake = FakeLineClient()
        with self.assertRaises(LineApiError):
            await fake.push(
                "U-recipient", tuple(StatusMessage(f"m{n}") for n in range(6))
            )
        self.assertEqual(fake.push_requests, [])


if __name__ == "__main__":
    unittest.main()
