from __future__ import annotations

import base64
import hashlib
import hmac
import json
import unittest

import httpx

from travelbot.line import HttpLineClient, LineApiError, verify_signature
from travelbot.models import OutboundMessage

from tests.helpers import FakeLineClient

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
        await client.reply("reply-token", "查詢中")
        await client.push("U-recipient", "票價通知")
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
                            "text": "立即查詢",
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
        await client.push_messages(
            "U-recipient",
            tuple(OutboundMessage(f"offer {n}") for n in range(5)),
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
            await client.push_messages(
                "U-recipient",
                tuple(OutboundMessage(f"offer {n}") for n in range(6)),
            )
        await client.close()
        self.assertEqual(requests, [])

    async def test_flex_message_serializes_alt_text_and_carousel_contents(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        carousel = {
            "type": "carousel",
            "contents": [
                {
                    "type": "bubble",
                    "body": {
                        "type": "box",
                        "layout": "vertical",
                        "contents": [{"type": "text", "text": "TPE ⇄ NRT", "wrap": True}],
                    },
                }
            ],
        }
        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        await client.push_messages(
            "U-recipient", (OutboundMessage("日本低價機票提醒：1 筆", flex=carousel),)
        )
        await client.close()
        payload = json.loads(requests[0].read())
        self.assertEqual(payload["messages"][0]["type"], "flex")
        self.assertEqual(payload["messages"][0]["altText"], "日本低價機票提醒：1 筆")
        self.assertEqual(payload["messages"][0]["contents"], carousel)
        self.assertEqual(
            payload["messages"][0]["quickReply"]["items"][0]["action"]["text"],
            "立即查詢",
        )

    async def test_overlong_flex_alt_text_is_rejected_not_silently_truncated(self) -> None:
        carousel = {"type": "carousel", "contents": []}
        client = HttpLineClient(
            "test-token",
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        )
        with self.assertRaises(LineApiError):
            await client.push_messages(
                "U-recipient", (OutboundMessage("x" * 1501, flex=carousel),)
            )
        await client.close()

    async def test_oversized_flex_json_is_rejected_before_sending(self) -> None:
        requests: list[httpx.Request] = []
        carousel = {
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
        client = HttpLineClient(
            "test-token",
            transport=httpx.MockTransport(
                lambda request: (requests.append(request), httpx.Response(200))[1]
            ),
        )
        with self.assertRaises(LineApiError):
            await client.push_messages(
                "U-recipient", (OutboundMessage("oversized carousel", flex=carousel),)
            )
        await client.close()
        self.assertEqual(requests, [])

    async def test_line_api_error_is_reported(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="rate limited")

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        with self.assertRaises(LineApiError):
            await client.reply("reply-token", "測試")
        await client.close()

    async def test_overlong_line_text_is_rejected_not_silently_truncated(self) -> None:
        client = HttpLineClient(
            "test-token",
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        )
        with self.assertRaises(LineApiError):
            await client.reply("reply-token", "x" * 5001)
        await client.close()

    async def test_line_text_limit_counts_utf16_code_units(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        with self.assertRaises(LineApiError):
            await client.reply("reply-token", "🍎" * 2501)
        await client.close()
        self.assertEqual(requests, [])


class FakeLineClientLimitTests(unittest.IsolatedAsyncioTestCase):
    """The test fake must reject what the real LINE client rejects, so
    service-level tests cannot deliver messages LINE would bounce."""

    async def test_fake_rejects_oversized_flex_json(self) -> None:
        fake = FakeLineClient()
        oversized = OutboundMessage(
            "oversized carousel",
            flex={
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
            },
        )
        with self.assertRaises(LineApiError):
            await fake.push_messages("U-recipient", (oversized,))
        self.assertEqual(fake.push_requests, [])
        self.assertEqual(fake.pushes, [])

    async def test_fake_rejects_overlong_alt_text_and_extra_messages(self) -> None:
        fake = FakeLineClient()
        with self.assertRaises(LineApiError):
            await fake.push_messages(
                "U-recipient", (OutboundMessage("x" * 1501, flex=EMPTY_CAROUSEL),)
            )
        with self.assertRaises(LineApiError):
            await fake.push_messages(
                "U-recipient", tuple(OutboundMessage(f"m{n}") for n in range(6))
            )
        self.assertEqual(fake.push_requests, [])


if __name__ == "__main__":
    unittest.main()
