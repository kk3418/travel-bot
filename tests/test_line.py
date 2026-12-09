from __future__ import annotations

import base64
import hashlib
import hmac
import json
import unittest

import httpx

from travelbot.line import HttpLineClient, LineApiError, verify_signature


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
        self.assertEqual(requests[0].read(), b'{"replyToken":"reply-token","messages":[{"type":"text","text":"\xe6\x9f\xa5\xe8\xa9\xa2\xe4\xb8\xad"}]}')
        self.assertEqual(requests[1].read(), b'{"to":"U-recipient","messages":[{"type":"text","text":"\xe7\xa5\xa8\xe5\x83\xb9\xe9\x80\x9a\xe7\x9f\xa5"}]}')

    async def test_batch_request_accepts_five_message_objects(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = HttpLineClient("test-token", transport=httpx.MockTransport(handler))
        await client.push_messages("U-recipient", tuple(f"offer {n}" for n in range(5)))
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
            await client.push_messages("U-recipient", tuple(f"offer {n}" for n in range(6)))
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


if __name__ == "__main__":
    unittest.main()
