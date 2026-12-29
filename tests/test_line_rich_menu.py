from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from travelbot.bot.line import HttpLineClient, LineApiError
from travelbot.bot.rich_menu import (
    RICH_MENU_CHAT_BAR_TEXT,
    RICH_MENU_HEIGHT,
    RICH_MENU_IMAGE_PATH,
    RICH_MENU_MAX_IMAGE_BYTES,
    RICH_MENU_NAME,
    RICH_MENU_WIDTH,
    RichMenuAssetError,
    build_rich_menu_payload,
    load_rich_menu_image,
)


class RichMenuAssetAndPayloadTests(unittest.TestCase):
    def test_AC5_build_payload_matches_existing_quick_reply_actions(self) -> None:
        payload = build_rich_menu_payload()
        self.assertEqual(
            payload,
            {
                "size": {"width": 2500, "height": 843},
                "selected": True,
                "name": RICH_MENU_NAME,
                "chatBarText": RICH_MENU_CHAT_BAR_TEXT,
                "areas": [
                    {
                        "bounds": {
                            "x": 0,
                            "y": 0,
                            "width": 1250,
                            "height": 843,
                        },
                        "action": {
                            "type": "message",
                            "label": "立即查詢",
                            "text": "/result",
                        },
                    },
                    {
                        "bounds": {
                            "x": 1250,
                            "y": 0,
                            "width": 1250,
                            "height": 843,
                        },
                        "action": {
                            "type": "message",
                            "label": "設定",
                            "text": "/settings",
                        },
                    },
                ],
            },
        )
        self.assertEqual(RICH_MENU_NAME, "travelbot-settings-menu-v2")
        self.assertLessEqual(len(RICH_MENU_NAME), 300)
        self.assertLessEqual(len(RICH_MENU_CHAT_BAR_TEXT), 14)

    def test_AC5_bundled_image_is_valid_2500x843_png(self) -> None:
        data = load_rich_menu_image()
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(int.from_bytes(data[16:20], "big"), RICH_MENU_WIDTH)
        self.assertEqual(int.from_bytes(data[20:24], "big"), RICH_MENU_HEIGHT)
        self.assertLessEqual(len(data), RICH_MENU_MAX_IMAGE_BYTES)
        self.assertTrue(RICH_MENU_IMAGE_PATH.is_file())

    def test_AC5_asset_validation_rejects_missing_and_bad_images(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaises(RichMenuAssetError):
                load_rich_menu_image(root / "missing.png")
            garbage = root / "garbage.png"
            garbage.write_bytes(b"not a png")
            with self.assertRaises(RichMenuAssetError):
                load_rich_menu_image(garbage)
            wrong_size = root / "wrong.png"
            wrong_size.write_bytes(
                b"\x89PNG\r\n\x1a\n"
                + b"\x00\x00\x00\rIHDR"
                + (10).to_bytes(4, "big")
                + (20).to_bytes(4, "big")
            )
            with self.assertRaises(RichMenuAssetError):
                load_rich_menu_image(wrong_size)


class LineRichMenuProvisioningTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, handler) -> HttpLineClient:
        return HttpLineClient(
            "test-token",
            transport=httpx.MockTransport(handler),
        )

    async def test_AC5_creates_uploads_and_sets_default_rich_menu(self) -> None:
        requests: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(
                {
                    "method": request.method,
                    "host": request.url.host,
                    "path": request.url.path,
                    "authorization": request.headers.get("authorization"),
                    "content_type": request.headers.get("content-type"),
                    "body": request.content,
                }
            )
            if request.method == "GET" and request.url.path == "/v2/bot/richmenu/list":
                return httpx.Response(
                    200,
                    json={
                        "richmenus": [
                            {"richMenuId": "other", "name": "other-menu"},
                            {
                                "richMenuId": "v1-menu",
                                "name": "travelbot-settings-menu",
                            },
                        ]
                    },
                )
            if request.method == "POST" and request.url.path == "/v2/bot/richmenu":
                return httpx.Response(200, json={"richMenuId": "richmenu-new"})
            if request.url.host == "api-data.line.me":
                return httpx.Response(200, json={})
            if request.url.path == "/v2/bot/user/all/richmenu/richmenu-new":
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "unexpected"})

        client = self._client(handler)
        try:
            rich_menu_id = await client.ensure_default_rich_menu()
        finally:
            await client.close()
        self.assertEqual(rich_menu_id, "richmenu-new")
        self.assertEqual(
            [(request["method"], request["host"], request["path"]) for request in requests],
            [
                ("GET", "api.line.me", "/v2/bot/richmenu/list"),
                ("POST", "api.line.me", "/v2/bot/richmenu"),
                (
                    "POST",
                    "api-data.line.me",
                    "/v2/bot/richmenu/richmenu-new/content",
                ),
                (
                    "POST",
                    "api.line.me",
                    "/v2/bot/user/all/richmenu/richmenu-new",
                ),
            ],
        )
        for request in requests:
            self.assertEqual(request["authorization"], "Bearer test-token")
        self.assertEqual(
            json.loads(requests[1]["body"]),
            build_rich_menu_payload(),
        )
        self.assertTrue(
            str(requests[1]["content_type"]).startswith("application/json")
        )
        self.assertEqual(requests[2]["content_type"], "image/png")
        self.assertEqual(requests[2]["body"], load_rich_menu_image())
        self.assertEqual(requests[3]["body"], b"")

    async def test_AC6_reuses_existing_same_name_rich_menu(self) -> None:
        requests: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "richmenus": [
                            {"richMenuId": "other", "name": "other-menu"},
                            {"richMenuId": "richmenu-old", "name": RICH_MENU_NAME},
                        ]
                    },
                )
            if request.url.path == "/v2/bot/user/all/richmenu/richmenu-old":
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "unexpected"})

        client = self._client(handler)
        try:
            rich_menu_id = await client.ensure_default_rich_menu()
        finally:
            await client.close()
        self.assertEqual(rich_menu_id, "richmenu-old")
        self.assertEqual(
            requests,
            [
                ("GET", "/v2/bot/richmenu/list"),
                ("POST", "/v2/bot/user/all/richmenu/richmenu-old"),
            ],
        )

    async def test_AC7_upload_failure_deletes_created_menu(self) -> None:
        requests: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(200, json={"richmenus": []})
            if request.url.path == "/v2/bot/richmenu":
                return httpx.Response(200, json={"richMenuId": "richmenu-new"})
            if request.url.host == "api-data.line.me":
                return httpx.Response(500, json={"message": "upload failed"})
            if request.method == "DELETE":
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "unexpected"})

        client = self._client(handler)
        try:
            with self.assertRaises(LineApiError):
                await client.ensure_default_rich_menu()
        finally:
            await client.close()
        self.assertEqual(
            requests,
            [
                ("GET", "/v2/bot/richmenu/list"),
                ("POST", "/v2/bot/richmenu"),
                ("POST", "/v2/bot/richmenu/richmenu-new/content"),
                ("DELETE", "/v2/bot/richmenu/richmenu-new"),
            ],
        )

    async def test_AC7_cancellation_during_upload_deletes_created_menu(self) -> None:
        requests: list[tuple[str, str]] = []
        upload_started = asyncio.Event()
        delete_done = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(200, json={"richmenus": []})
            if request.url.path == "/v2/bot/richmenu":
                return httpx.Response(200, json={"richMenuId": "richmenu-new"})
            if request.url.host == "api-data.line.me":
                upload_started.set()
                await asyncio.Event().wait()
            if request.method == "DELETE":
                delete_done.set()
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "unexpected"})

        client = self._client(handler)
        task = asyncio.create_task(client.ensure_default_rich_menu())
        try:
            await asyncio.wait_for(upload_started.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(delete_done.wait(), timeout=1)
        finally:
            await client.close()
        self.assertEqual(
            requests,
            [
                ("GET", "/v2/bot/richmenu/list"),
                ("POST", "/v2/bot/richmenu"),
                ("POST", "/v2/bot/richmenu/richmenu-new/content"),
                ("DELETE", "/v2/bot/richmenu/richmenu-new"),
            ],
        )

    async def test_AC7_cleanup_failure_still_raises_original_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"richmenus": []})
            if request.url.path == "/v2/bot/richmenu":
                return httpx.Response(200, json={"richMenuId": "richmenu-new"})
            if request.url.host == "api-data.line.me":
                return httpx.Response(500, json={"message": "upload failed"})
            return httpx.Response(500, json={"message": "delete failed"})

        client = self._client(handler)
        try:
            with self.assertLogs("travelbot.bot.line", level="WARNING"):
                with self.assertRaises(LineApiError):
                    await client.ensure_default_rich_menu()
        finally:
            await client.close()

    async def test_AC7_set_default_failure_for_new_menu_deletes_it(self) -> None:
        requests: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(200, json={"richmenus": []})
            if request.url.path == "/v2/bot/richmenu":
                return httpx.Response(200, json={"richMenuId": "richmenu-new"})
            if request.url.host == "api-data.line.me":
                return httpx.Response(200, json={})
            if request.url.path == "/v2/bot/user/all/richmenu/richmenu-new":
                return httpx.Response(500, json={"message": "default failed"})
            if request.method == "DELETE":
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "unexpected"})

        client = self._client(handler)
        try:
            with self.assertRaises(LineApiError):
                await client.ensure_default_rich_menu()
        finally:
            await client.close()
        self.assertEqual(
            requests,
            [
                ("GET", "/v2/bot/richmenu/list"),
                ("POST", "/v2/bot/richmenu"),
                ("POST", "/v2/bot/richmenu/richmenu-new/content"),
                ("POST", "/v2/bot/user/all/richmenu/richmenu-new"),
                ("DELETE", "/v2/bot/richmenu/richmenu-new"),
            ],
        )

    async def test_AC6_existing_menu_set_default_failure_does_not_delete(self) -> None:
        requests: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "richmenus": [
                            {
                                "richMenuId": "richmenu-old",
                                "name": RICH_MENU_NAME,
                            }
                        ]
                    },
                )
            return httpx.Response(500, json={"message": "default failed"})

        client = self._client(handler)
        try:
            with self.assertRaises(LineApiError) as raised:
                await client.ensure_default_rich_menu()
        finally:
            await client.close()
        self.assertIn("delete it manually", str(raised.exception))
        self.assertEqual(
            requests,
            [
                ("GET", "/v2/bot/richmenu/list"),
                ("POST", "/v2/bot/user/all/richmenu/richmenu-old"),
            ],
        )

    async def test_AC5_invalid_api_responses_raise_line_api_error(self) -> None:
        def bad_list(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"richmenus": "bad"})

        def invalid_json(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not-json")

        def missing_id(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"richmenus": []})
            return httpx.Response(200, json={})

        for mode, handler in (
            ("list_not_list", bad_list),
            ("invalid_json", invalid_json),
            ("missing_rich_menu_id", missing_id),
        ):
            with self.subTest(mode=mode):
                client = self._client(handler)
                try:
                    with self.assertRaises(LineApiError):
                        await client.ensure_default_rich_menu()
                finally:
                    await client.close()

    async def test_AC7_blank_token_and_asset_error_make_no_http_requests(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        blank = HttpLineClient(
            "",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(LineApiError):
                await blank.ensure_default_rich_menu()
        finally:
            await blank.close()
        self.assertEqual(requests, [])

        with mock.patch(
            "travelbot.bot.line.load_rich_menu_image",
            side_effect=RichMenuAssetError("bad asset"),
        ):
            client = self._client(handler)
            try:
                with self.assertRaises(LineApiError):
                    await client.ensure_default_rich_menu()
            finally:
                await client.close()
        self.assertEqual(requests, [])
