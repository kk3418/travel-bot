from __future__ import annotations

import base64
import hashlib
import hmac
import itertools
import json
import unittest
import unittest.mock
from datetime import date

import httpx

from tests.helpers import (
    expected_line_quick_reply_items,
    make_offer,
    render_line_message,
)
from travelbot.bot.base import ReplyTarget
from travelbot.bot.compose import compact_offer_airline_tag
from travelbot.bot.line import (
    HttpLineClient,
    LineApiError,
    _line_alt_text,
    _line_text,
    _message_objects,
    build_offer_bubble,
    build_offer_carousel,
    carousel_alt_text,
    compose_carousel,
    flex_payload_fits,
    verify_signature,
)
from travelbot.bot.message import CarouselMessage, StatusMessage
from travelbot.models import SearchOutcome

EMPTY_CAROUSEL = {"type": "carousel", "contents": []}
SETTINGS_BASE = "https://line-settings.example.test/line/settings#token="


def make_line_client(handler, *, factory=None) -> HttpLineClient:
    if factory is None:
        counter = itertools.count(1)

        def factory(user_id: str) -> str:
            return f"{SETTINGS_BASE}{user_id}-{next(counter)}"

    return HttpLineClient(
        "test-token",
        transport=httpx.MockTransport(handler),
        settings_url_factory=factory,
    )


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

        urls: list[str] = []

        def factory(user_id: str) -> str:
            url = f"{SETTINGS_BASE}{user_id}-{len(urls) + 1}"
            urls.append(url)
            return url

        client = make_line_client(handler, factory=factory)
        await client.reply(
            ReplyTarget("reply-token", user_id="U-user"),
            (StatusMessage("查詢中"),),
        )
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
        self.assertEqual(
            reply_payload["messages"][0]["quickReply"]["items"],
            expected_line_quick_reply_items(
                SETTINGS_BASE + "U-user-1"
            ),
        )
        self.assertEqual(
            push_payload["messages"][0]["quickReply"]["items"],
            expected_line_quick_reply_items(
                SETTINGS_BASE + "U-recipient-2"
            ),
        )
        self.assertNotEqual(reply_payload, push_payload)

    async def test_each_message_object_gets_a_fresh_settings_url(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = make_line_client(handler)
        await client.push(
            "U-recipient",
            (StatusMessage("一"), StatusMessage("二"), StatusMessage("三")),
        )
        await client.close()
        payload = json.loads(requests[0].read())
        uris = [
            message["quickReply"]["items"][1]["action"]["uri"]
            for message in payload["messages"]
        ]
        self.assertEqual(len(set(uris)), 3)
        self.assertTrue(
            all(uri.startswith(SETTINGS_BASE) for uri in uris)
        )

    async def test_reply_requires_user_id_and_factory(self) -> None:
        client = make_line_client(
            lambda request: httpx.Response(200, json={})
        )
        with self.assertRaises(LineApiError):
            await client.reply(
                ReplyTarget("reply-token"), (StatusMessage("測試"),)
            )
        await client.close()

        no_factory = HttpLineClient(
            "test-token",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={})
            ),
        )
        with self.assertRaises(LineApiError):
            await no_factory.reply(
                ReplyTarget("reply-token", user_id="U-1"),
                (StatusMessage("測試"),),
            )
        await no_factory.close()

    async def test_batch_request_accepts_five_message_objects(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = make_line_client(handler)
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

        client = make_line_client(handler)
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
        client = make_line_client(handler)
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
            expected_line_quick_reply_items(
                f"{SETTINGS_BASE}U-recipient-1"
            ),
        )

    async def test_line_api_error_is_reported(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="rate limited")

        client = make_line_client(handler)
        with self.assertRaises(LineApiError):
            await client.reply(
                ReplyTarget("reply-token", user_id="U-1"),
                (StatusMessage("測試"),),
            )
        await client.close()

    async def test_overlong_line_text_is_rejected_not_silently_truncated(self) -> None:
        client = make_line_client(
            lambda request: httpx.Response(200)
        )
        with self.assertRaises(LineApiError):
            await client.reply(
                ReplyTarget("reply-token", user_id="U-1"),
                (StatusMessage("x" * 5001),),
            )
        await client.close()

    async def test_line_text_limit_counts_utf16_code_units(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={})

        client = make_line_client(handler)
        with self.assertRaises(LineApiError):
            await client.reply(
                ReplyTarget("reply-token", user_id="U-1"),
                (StatusMessage("🍎" * 2501),),
            )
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


class LineQuickReplyAndHelpRenderTests(unittest.TestCase):
    def test_AC8_text_message_has_two_buttons_in_order(self) -> None:
        payload = render_line_message(
            StatusMessage("查詢中"),
            settings_uri="https://line.example.test/line/settings#token=abc",
        )
        self.assertEqual(payload["type"], "text")
        self.assertEqual(
            payload["quickReply"]["items"],
            expected_line_quick_reply_items(
                "https://line.example.test/line/settings#token=abc"
            ),
        )
        self.assertEqual(len(payload["quickReply"]["items"]), 2)
        self.assertLessEqual(len(payload["quickReply"]["items"]), 13)

    def test_AC8_carousel_and_help_share_two_button_quick_reply(self) -> None:
        for message in (
            CarouselMessage(offers=(make_offer(),)),
            StatusMessage(
                "需要調整設定嗎？",
                line_help_uri="https://line.example.test/line/settings#token=help-short",
            ),
        ):
            with self.subTest(message=type(message).__name__):
                payload = render_line_message(
                    message,
                    settings_uri="https://line.example.test/line/settings#token=qr",
                )
                self.assertEqual(
                    payload["quickReply"]["items"],
                    expected_line_quick_reply_items(
                        "https://line.example.test/line/settings#token=qr"
                    ),
                )
                self.assertNotIn("datetimepicker", json.dumps(payload))

    def test_AC_ADD6_help_renders_flex_bubble_with_uri_button(self) -> None:
        uri = "https://line.example.test/line/settings#token=short-1"
        payload = render_line_message(
            StatusMessage("需要調整設定嗎？", line_help_uri=uri)
        )
        self.assertEqual(payload["type"], "flex")
        self.assertEqual(payload["altText"], "需要調整設定嗎？")
        contents = payload["contents"]["body"]["contents"]
        self.assertEqual(contents[0]["type"], "text")
        self.assertEqual(contents[0]["text"], "需要調整設定嗎？")
        self.assertEqual(
            contents[1],
            {
                "type": "button",
                "style": "primary",
                "action": {
                    "type": "uri",
                    "label": "開啟設定",
                    "uri": uri,
                },
            },
        )
        items = payload["quickReply"]["items"]
        self.assertEqual(items[0]["action"]["label"], "立即查詢")
        self.assertEqual(items[1]["action"]["label"], "設定")

    def test_help_uri_must_be_https_within_limit(self) -> None:
        for bad_uri in (
            "http://line.example.test/line/settings#token=x",
            "javascript:alert(1)",
            "https://example.test/" + "x" * 10001,
            "",
        ):
            with self.subTest(uri=bad_uri[:30]):
                with self.assertRaises(LineApiError):
                    render_line_message(
                        StatusMessage("說明", line_help_uri=bad_uri)
                    )

    def test_AC8_uri_action_accepts_uppercase_https_scheme(self) -> None:
        payload = render_line_message(
            StatusMessage("查詢中"),
            settings_uri="HTTPS://line.example.test/line/settings#token=abc",
        )
        self.assertEqual(
            payload["quickReply"]["items"][1]["action"]["uri"],
            "HTTPS://line.example.test/line/settings#token=abc",
        )

    def test_AC8_uri_action_rejects_backslash(self) -> None:
        with self.assertRaises(LineApiError):
            render_line_message(
                StatusMessage("查詢中"),
                settings_uri="https://line.example.test\\line#token=abc",
            )

    def test_message_objects_requires_factory(self) -> None:
        with self.assertRaises(LineApiError):
            _message_objects((StatusMessage("查詢中"),))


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
        for message in messages:
            payload = render_line_message(message)
            self.assertEqual(payload["type"], "flex")
            self.assertEqual(
                payload["quickReply"]["items"],
                expected_line_quick_reply_items(),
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
        payload = render_line_message(messages[0])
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

    def test_carousel_alt_text_reports_offers_not_days(self) -> None:
        text = carousel_alt_text(
            (make_offer(total_price_twd=16780), make_offer(total_price_twd=15000))
        )
        self.assertEqual(
            text, "TPE ⇄ FUK 低價機票提醒：2 筆，最低 NT$15,000"
        )

    def test_AC6_line_bubble_tags_transfer_offers_only(self) -> None:
        direct = make_offer(total_price_twd=16780, stops=0)
        transfer = make_offer(total_price_twd=15980, stops=1)
        two_stops = make_offer(total_price_twd=14980, stops=2)
        three_stops = make_offer(total_price_twd=13980, stops=3)
        direct_bubble = json.dumps(
            build_offer_bubble(direct), ensure_ascii=False
        )
        transfer_bubble = json.dumps(
            build_offer_bubble(transfer), ensure_ascii=False
        )
        self.assertNotIn("轉機", direct_bubble)
        self.assertIn("轉機 1 次", transfer_bubble)
        self.assertIn(
            "轉機 2 次",
            json.dumps(build_offer_bubble(two_stops), ensure_ascii=False),
        )
        self.assertIn(
            "轉機 3 次",
            json.dumps(build_offer_bubble(three_stops), ensure_ascii=False),
        )

        payload = render_line_message(
            CarouselMessage(offers=(direct, transfer, two_stops))
        )
        bubbles = payload["contents"]["contents"]
        self.assertNotIn(
            "轉機", json.dumps(bubbles[0], ensure_ascii=False)
        )
        self.assertIn(
            "轉機 1 次", json.dumps(bubbles[1], ensure_ascii=False)
        )
        self.assertIn(
            "轉機 2 次", json.dumps(bubbles[2], ensure_ascii=False)
        )

    def test_AC5_line_bubble_shows_codeshare_tag_and_compact_fallback(self) -> None:
        shared = make_offer(
            airline="全日空航空",
            airline_code="NH",
            airline_tag="承攬：長榮航空",
            total_price_twd=15980,
        )
        bubble = build_offer_bubble(shared)
        rendered = json.dumps(bubble, ensure_ascii=False)
        self.assertIn("全日空航空", rendered)
        self.assertIn("承攬：長榮航空", rendered)
        self.assertNotIn("（承攬：", rendered)

        transfer_only = make_offer(stops=1, total_price_twd=14980)
        transfer_header = build_offer_bubble(transfer_only)["header"]
        assert isinstance(transfer_header, dict)
        transfer_contents = transfer_header["contents"]
        assert isinstance(transfer_contents, list)
        # Existing transfer-only layout stays title + tag on one row.
        self.assertEqual(len(transfer_contents), 1)
        first_row = transfer_contents[0]
        assert isinstance(first_row, dict)
        self.assertEqual(first_row["layout"], "horizontal")
        row_contents = first_row["contents"]
        assert isinstance(row_contents, list)
        self.assertEqual(len(row_contents), 2)
        self.assertEqual(row_contents[1]["contents"][0]["text"], "轉機 1 次")

        two_stops = make_offer(stops=2, total_price_twd=13980)
        two_stops_header = build_offer_bubble(two_stops)["header"]
        assert isinstance(two_stops_header, dict)
        two_stops_contents = two_stops_header["contents"]
        assert isinstance(two_stops_contents, list)
        self.assertEqual(len(two_stops_contents), 1)
        self.assertEqual(two_stops_contents[0]["layout"], "horizontal")
        self.assertEqual(
            two_stops_contents[0]["contents"][1]["contents"][0]["text"],
            "轉機 2 次",
        )

        both = make_offer(
            airline="法國航空",
            airline_code="AF",
            airline_tag="承攬：中華航空",
            stops=1,
            total_price_twd=14980,
        )
        both_bubble_obj = build_offer_bubble(both)
        both_bubble = json.dumps(both_bubble_obj, ensure_ascii=False)
        self.assertIn("轉機 1 次", both_bubble)
        self.assertIn("承攬：中華航空", both_bubble)
        both_header = both_bubble_obj["header"]
        assert isinstance(both_header, dict)
        both_contents = both_header["contents"]
        assert isinstance(both_contents, list)
        self.assertEqual(len(both_contents), 2)
        self.assertEqual(both_contents[0]["layout"], "horizontal")
        self.assertEqual(
            both_contents[0]["contents"][1]["contents"][0]["text"],
            "轉機 1 次",
        )
        self.assertEqual(
            both_contents[1]["contents"][0]["contents"][0]["text"],
            "承攬：中華航空",
        )

        # Real 50 KB boundary: full tags overflow by a few bytes while the
        # compact "承攬" tag fits, so all five offers must be kept.
        full_tag = "承攬：" + "航" * 10
        offers = tuple(
            make_offer(
                total_price_twd=15000 + index,
                airline="航" * 2930,
                airline_code="NH",
                airline_tag=full_tag,
            )
            for index in range(5)
        )
        compact_offers = tuple(
            compact_offer_airline_tag(offer) for offer in offers
        )
        self.assertTrue(
            flex_payload_fits(
                build_offer_carousel(
                    tuple(build_offer_bubble(offer) for offer in compact_offers)
                )
            )
        )
        self.assertFalse(
            flex_payload_fits(
                build_offer_carousel(
                    tuple(build_offer_bubble(offer) for offer in offers)
                )
            )
        )
        messages = compose_carousel(
            SearchOutcome(status="results", offers=offers)
        )
        self.assertEqual(len(messages), 1)
        self.assertIsInstance(messages[0], CarouselMessage)
        self.assertEqual(len(messages[0].offers), 5)
        self.assertEqual(
            [offer.airline_tag for offer in messages[0].offers],
            ["承攬"] * 5,
        )
        self.assertTrue(
            flex_payload_fits(
                build_offer_carousel(
                    tuple(
                        build_offer_bubble(offer)
                        for offer in messages[0].offers
                    )
                )
            )
        )

    def test_AC6_twenty_transfer_offers_still_fit_and_split(self) -> None:
        offers = tuple(
            make_offer(total_price_twd=15000 + index, stops=1)
            for index in range(20)
        )
        messages = compose_carousel(
            SearchOutcome(status="results", offers=offers)
        )
        self.assertEqual([len(message.offers) for message in messages], [5, 5, 5, 5])
        for message in messages:
            payload = render_line_message(message)
            self.assertEqual(payload["type"], "flex")
            self.assertIn(
                "轉機 1 次", json.dumps(payload, ensure_ascii=False)
            )
            self.assertLessEqual(
                len(json.dumps(payload["contents"], ensure_ascii=False).encode("utf-8")),
                50 * 1024,
            )


    def test_AC1_AC8_twenty_five_offers_split_into_five_messages(self) -> None:
        offers = tuple(
            make_offer(total_price_twd=15000 + index) for index in range(26)
        )
        messages = compose_carousel(
            SearchOutcome(status="results", offers=offers)
        )
        self.assertEqual(len(messages), 5)
        self.assertEqual(
            [len(message.offers) for message in messages],
            [5, 5, 5, 5, 5],
        )
        delivered = [offer for message in messages for offer in message.offers]
        self.assertEqual(delivered, list(offers[:25]))
        payloads = [
            _message_objects(
                (message,),
                settings_url_factory=lambda: "https://example.test/settings",
            )[0]
            for message in messages
        ]
        self.assertEqual(len(payloads), 5)
        for payload in payloads:
            self.assertEqual(payload["type"], "flex")
            self.assertLessEqual(
                len(
                    json.dumps(
                        payload["contents"], ensure_ascii=False
                    ).encode("utf-8")
                ),
                50 * 1024,
            )


if __name__ == "__main__":
    unittest.main()
