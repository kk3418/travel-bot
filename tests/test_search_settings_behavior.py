from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import uvicorn

from tests.helpers import (
    FakeLineClient,
    make_date_result,
    make_offer,
    make_settings,
    message_text_content,
)
from travelbot.api import create_app
from travelbot.models import UserSearchSettings
from travelbot.service import (
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
)


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


class SearchSettingsProvider:
    configured = True

    def __init__(self, *, fail_trip_days: int | None = None) -> None:
        self.fail_trip_days = fail_trip_days
        self.plans = []

    async def search(self, plan, *, now):
        self.plans.append(plan)
        if plan.trip_days == self.fail_trip_days:
            raise RuntimeError("blocked")
        return tuple(
            make_date_result(
                departure_date,
                return_date=plan.return_date(departure_date),
                offers=(
                    make_offer(
                        origin=plan.origin,
                        destination=plan.destination,
                        departure_date=departure_date,
                        return_date=plan.return_date(departure_date),
                    ),
                ),
            )
            for departure_date in plan.departure_dates
        )


class BlockingProvider:
    configured = True

    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def search(self, plan, *, now):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return (
            make_date_result(
                plan.departure_dates[0],
                return_date=plan.return_date(plan.departure_dates[0]),
                offers=(
                    make_offer(
                        origin=plan.origin,
                        destination=plan.destination,
                        departure_date=plan.departure_dates[0],
                        return_date=plan.return_date(plan.departure_dates[0]),
                    ),
                ),
            ),
        )


class GatedReplyLine(FakeLineClient):
    def __init__(self) -> None:
        super().__init__()
        self.reply_started = asyncio.Event()
        self.release_reply = asyncio.Event()

    async def reply(self, reply_token: str, text: str) -> None:
        self.reply_started.set()
        await self.release_reply.wait()
        await super().reply(reply_token, text)


async def _start_server(app):
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not server.started:
        if loop.time() > deadline:
            server.should_exit = True
            await task
            raise AssertionError("uvicorn did not start within timeout")
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


class SearchSettingsBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self._servers: list[tuple[httpx.AsyncClient, uvicorn.Server, asyncio.Task]] = []
        self._event_counter = 0

    async def asyncTearDown(self) -> None:
        while self._servers:
            await self._stop_server(*self._servers.pop())
        self.temp_dir.cleanup()

    async def _launch(self, settings, provider, line):
        from travelbot.store import NotificationStore

        notification_store = NotificationStore(settings.state_path)
        app = create_app(
            settings,
            provider=provider,
            line_client=line,
            store=notification_store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        server, task, port = await _start_server(app)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
        self._servers.append((client, server, task))
        return app, client

    @staticmethod
    async def _stop_server(client, server, task) -> None:
        await client.aclose()
        server.should_exit = True
        await task

    async def _post_event(self, client, settings, user_id, text) -> int:
        self._event_counter += 1
        event_id = f"event-{self._event_counter}"
        body = json.dumps(
            {
                "events": [
                    {
                        "type": "message",
                        "webhookEventId": event_id,
                        "replyToken": f"{event_id}-reply",
                        "source": {"type": "user", "userId": user_id},
                        "message": {
                            "id": event_id,
                            "type": "text",
                            "text": text,
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
        signature = base64.b64encode(
            hmac.new(
                settings.line_channel_secret.encode(),
                body,
                hashlib.sha256,
            ).digest()
        ).decode()
        response = await client.post(
            "/webhook",
            content=body,
            headers={
                "x-line-signature": signature,
                "content-type": "application/json",
            },
        )
        return response.status_code

    async def _command(self, client, settings, line, user_id, text) -> None:
        line.reply_event.clear()
        expected = len(line.reply_requests) + 1
        self.assertEqual(
            await self._post_event(client, settings, user_id, text), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) < expected:
            await asyncio.sleep(0)

    async def _immediate_query_ack_then_push(
        self, client, settings, line, user_id
    ) -> None:
        line.reply_event.clear()
        line.push_event.clear()
        expected_replies = len(line.reply_requests) + 1
        expected_pushes = len(line.push_requests) + 1
        self.assertEqual(
            await self._post_event(client, settings, user_id, "/查詢"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        await asyncio.wait_for(line.push_event.wait(), timeout=2)
        while (
            len(line.reply_requests) < expected_replies
            or len(line.push_requests) < expected_pushes
        ):
            await asyncio.sleep(0)

    async def test_AC2_AC3_AC4_commands_cache_and_restart_persistence(
        self,
    ) -> None:
        settings = make_settings(
            self.root,
            line_allowed_user_ids=("U-a", "U-b"),
        )
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)

        await self._command(
            client, settings, line, "U-a", "/日期 2027-02-08 2027-02-21"
        )
        await self._command(
            client, settings, line, "U-b", "/日期 2027-02-08 2027-02-21"
        )
        await self._command(client, settings, line, "U-a", "/目的地 kix")
        await self._command(client, settings, line, "U-a", "/天數 8")
        self.assertIn("8 天", line.reply_requests[-1][1][0].text)
        await self._command(client, settings, line, "U-a", "/天數")
        self.assertIn("8 天", line.reply_requests[-1][1][0].text)
        await self._command(client, settings, line, "U-a", "/天數 1")
        self.assertIn("2～14", line.reply_requests[-1][1][0].text)
        await self._command(client, settings, line, "U-a", "/天數")
        self.assertIn("8 天", line.reply_requests[-1][1][0].text)
        self.assertEqual(provider.plans, [])

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-a"
        )
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        a_result = line.push_requests[-1][1][0]
        self.assertIn("回程 2027-02-15", message_text_content(a_result))
        self.assertIn("TPE ⇄ KIX", message_text_content(a_result))

        await self._immediate_query_ack_then_push(
            client, settings, line, "U-b"
        )
        b_result = line.push_requests[-1][1][0]
        self.assertIn("回程 2027-02-13", message_text_content(b_result))
        self.assertEqual([plan.trip_days for plan in provider.plans], [8, 6])

        # A's 8-day cache coexists with B's 6-day cache.
        replies_before = len(line.reply_requests)
        pushes_before = len(line.push_requests)
        line.reply_event.clear()
        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/查詢"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) == replies_before:
            await asyncio.sleep(0)
        cached = line.reply_requests[-1][1][0]
        self.assertEqual((cached.text, cached.flex), (a_result.text, a_result.flex))
        self.assertEqual(len(line.push_requests), pushes_before)
        self.assertEqual(len(provider.plans), 2)

        await self._stop_server(*self._servers.pop())
        # Restart the service against the same SQLite database.
        provider2 = SearchSettingsProvider()
        line2 = FakeLineClient()
        _, client2 = await self._launch(settings, provider2, line2)
        await self._command(client2, settings, line2, "U-a", "/天數")
        self.assertIn("8 天", line2.reply_requests[-1][1][0].text)
        await self._command(client2, settings, line2, "U-a", "/目的地")
        self.assertIn("KIX", line2.reply_requests[-1][1][0].text)
        await self._command(client2, settings, line2, "U-a", "/重設")
        self.assertIn("6 天", line2.reply_requests[-1][1][0].text)
        self.assertIn("FUK", line2.reply_requests[-1][1][0].text)
        await self._immediate_query_ack_then_push(
            client2, settings, line2, "U-a"
        )
        self.assertEqual(provider2.plans[-1].trip_days, 6)
        self.assertEqual(provider2.plans[-1].destination, "FUK")

    async def test_AC5_AC6_daily_push_groups_and_failure_isolation(self) -> None:
        settings = make_settings(
            self.root,
            line_allowed_user_ids=("U-a", "U-b", "U-c"),
        )
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)
        for user_id in ("U-a", "U-b", "U-c"):
            await self._command(
                client,
                settings,
                line,
                user_id,
                "/日期 2027-02-08 2027-02-21",
            )
        await self._command(client, settings, line, "U-a", "/天數 8")
        await self._command(client, settings, line, "U-c", "/天數 8")

        result = await app.state.service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual([plan.trip_days for plan in provider.plans], [8, 6])
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-c", "U-b"],
        )
        by_recipient = {
            recipient: messages[0] for recipient, messages in line.push_requests
        }
        self.assertEqual(
            (by_recipient["U-a"].text, by_recipient["U-a"].flex),
            (by_recipient["U-c"].text, by_recipient["U-c"].flex),
        )
        self.assertIn(
            "回程 2027-02-15", message_text_content(by_recipient["U-a"])
        )
        self.assertIn(
            "回程 2027-02-13", message_text_content(by_recipient["U-b"])
        )
        await self._stop_server(*self._servers.pop())

        failure_root = self.root / "failure"
        failure_root.mkdir()
        failing_settings = make_settings(
            failure_root,
            line_allowed_user_ids=("U-a", "U-b"),
        )
        failing_provider = SearchSettingsProvider(fail_trip_days=6)
        failing_line = FakeLineClient()
        app2, client2 = await self._launch(
            failing_settings, failing_provider, failing_line
        )
        await self._command(
            client2, failing_settings, failing_line, "U-a", "/天數 8"
        )
        result2 = await app2.state.service.run_daily_search(NOW)
        self.assertEqual(result2.status, "notified_partial")
        self.assertEqual(
            [recipient for recipient, _ in failing_line.push_requests], ["U-a"]
        )

    async def test_AC1_AC8_per_user_destination_dates_and_daily_grouping(
        self,
    ) -> None:
        settings = make_settings(
            self.root,
            line_allowed_user_ids=("U-a", "U-b", "U-c"),
        )
        provider = SearchSettingsProvider()
        line = FakeLineClient()
        app, client = await self._launch(settings, provider, line)
        for user_id, destination in (("U-a", "kix"), ("U-c", "KIX")):
            await self._command(
                client, settings, line, user_id, f"/目的地 {destination}"
            )
            await self._command(
                client,
                settings,
                line,
                user_id,
                "/日期 2027-02-08 2027-02-21",
            )
            await self._command(client, settings, line, user_id, "/天數 8")
        await self._command(
            client,
            settings,
            line,
            "U-b",
            "/日期 2027-02-08 2027-02-21",
        )
        result = await app.state.service.run_daily_search(NOW)
        self.assertEqual(result.status, "notified")
        self.assertEqual(
            [(plan.destination, plan.trip_days) for plan in provider.plans],
            [("KIX", 8), ("FUK", 6)],
        )
        self.assertEqual(
            [recipient for recipient, _ in line.push_requests],
            ["U-a", "U-c", "U-b"],
        )
        by_recipient = {
            recipient: messages[0] for recipient, messages in line.push_requests
        }
        self.assertEqual(
            (by_recipient["U-a"].text, by_recipient["U-a"].flex),
            (by_recipient["U-c"].text, by_recipient["U-c"].flex),
        )
        self.assertIn(
            "TPE ⇄ KIX", message_text_content(by_recipient["U-a"])
        )
        self.assertIn(
            "回程 2027-02-15", message_text_content(by_recipient["U-a"])
        )
        self.assertIn(
            "TPE ⇄ FUK", message_text_content(by_recipient["U-b"])
        )
        self.assertIn(
            "回程 2027-02-13", message_text_content(by_recipient["U-b"])
        )

    async def test_AC7_AC8_AC9_ack_order_failure_and_direct_statuses(self) -> None:
        settings = make_settings(
            self.root,
            line_allowed_user_ids=("U-a",),
            daily_search_limit=1,
        )
        provider = BlockingProvider()
        line = GatedReplyLine()
        app, client = await self._launch(settings, provider, line)

        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/查詢"), 200
        )
        await asyncio.wait_for(line.reply_started.wait(), timeout=2)
        for _ in range(5):
            await asyncio.sleep(0)
        # The provider must not start until the ACK reply finishes.
        self.assertEqual(provider.calls, 0)
        self.assertEqual(line.push_requests, [])
        line.release_reply.set()
        await asyncio.wait_for(provider.started.wait(), timeout=2)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUERY_IN_PROGRESS_MESSAGE
        )
        self.assertEqual(line.push_requests, [])
        provider.release.set()
        await asyncio.wait_for(line.push_event.wait(), timeout=2)
        self.assertIn(
            "回程 2027-01-19", message_text_content(line.push_requests[-1][1][0])
        )

        # Same criteria cache hit: direct reply, no ACK and no push.
        line.reply_event.clear()
        pushes_before = len(line.push_requests)
        replies_before = len(line.reply_requests)
        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/查詢"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) == replies_before:
            await asyncio.sleep(0)
        self.assertIsNotNone(line.reply_requests[-1][1][0].flex)
        self.assertEqual(len(line.push_requests), pushes_before)

        # A different trip_days has no cache and the daily quota of 1 is spent:
        # direct quota reply, no ACK, no push.
        app.state.service.store.save_user_search_settings(
            "U-a", UserSearchSettings(trip_days=8), NOW
        )
        line.reply_event.clear()
        replies_before = len(line.reply_requests)
        self.assertEqual(
            await self._post_event(client, settings, "U-a", "/查詢"), 200
        )
        await asyncio.wait_for(line.reply_event.wait(), timeout=2)
        while len(line.reply_requests) == replies_before:
            await asyncio.sleep(0)
        self.assertEqual(
            line.reply_requests[-1][1][0].text, QUOTA_EXHAUSTED_MESSAGE
        )
        self.assertEqual(len(line.push_requests), pushes_before)
        await self._stop_server(*self._servers.pop())

        # ACK reply failure logs a warning and still pushes the result.
        failure_root = self.root / "ack-failure"
        failure_root.mkdir()
        failure_settings = make_settings(
            failure_root,
            line_allowed_user_ids=("U-a",),
        )
        failure_line = FakeLineClient()
        failure_line.fail_reply_request_at = 1
        failure_provider = SearchSettingsProvider()
        _, client2 = await self._launch(
            failure_settings, failure_provider, failure_line
        )
        with self.assertLogs("travelbot.service", level="WARNING") as logs:
            self.assertEqual(
                await self._post_event(
                    client2, failure_settings, "U-a", "/查詢"
                ),
                200,
            )
            await asyncio.wait_for(failure_line.push_event.wait(), timeout=2)
        self.assertTrue(
            any(
                "in-progress ACK failed" in record.getMessage()
                for record in logs.records
            )
        )
        self.assertIn(
            "回程 2027-01-19",
            message_text_content(failure_line.push_requests[-1][1][0]),
        )


if __name__ == "__main__":
    unittest.main()
