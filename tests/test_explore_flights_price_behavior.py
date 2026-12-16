from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import uvicorn

from tests.helpers import (
    FakeFlightProvider,
    FakeLineClient,
    make_date_result,
    make_offer,
    make_settings,
)
from travelbot.api import create_app
from travelbot.store import NotificationStore


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
TOKEN = "behavior-query-token-0123456789abcdef"
QUERY_PATH = "/explore-flights-price"
QUERY_PARAMS = {
    "date_start": "2027-02-08",
    "date_end": "2027-02-10",
    "trip_days": "2",
}
STARTUP_TIMEOUT_SECONDS = 10.0


async def _start_server(app) -> tuple[uvicorn.Server, asyncio.Task, int]:
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    loop = asyncio.get_event_loop()
    deadline = loop.time() + STARTUP_TIMEOUT_SECONDS
    while not server.started:
        if loop.time() > deadline:
            server.should_exit = True
            await task
            raise AssertionError("uvicorn did not start within timeout")
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


async def _stop_server(server: uvicorn.Server, task: asyncio.Task) -> None:
    server.should_exit = True
    await task


class ExploreFlightsPriceEndpointBehaviorTests(unittest.IsolatedAsyncioTestCase):
    """Black-box checks of GET /explore-flights-price over a real HTTP socket.

    The app is real FastAPI wired to a real SQLite store (temp DB) and the
    real in-process search pipeline; only the flight provider and LINE
    client are fakes, per the repo's behavior-test convention.
    """

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = make_settings(self.root, query_token=TOKEN)
        self.store = NotificationStore(self.root / "state.sqlite3")
        self.provider = FakeFlightProvider(
            (
                make_date_result(
                    date(2027, 2, 8),
                    return_date=date(2027, 2, 9),
                    offers=(
                        make_offer(
                            departure_date=date(2027, 2, 8),
                            return_date=date(2027, 2, 9),
                        ),
                    ),
                ),
                make_date_result(
                    date(2027, 2, 9),
                    status="error",
                    error_message="provider timeout",
                ),
            )
        )
        self.line = FakeLineClient()
        app = create_app(
            self.settings,
            provider=self.provider,
            line_client=self.line,
            store=self.store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        self.server, self.server_task, self.port = await _start_server(app)
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.port}",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await _stop_server(self.server, self.server_task)
        self.store.close()
        self.temp_dir.cleanup()

    async def test_real_http_query_returns_result_json(self) -> None:
        response = await self.client.get(QUERY_PATH, params=QUERY_PARAMS)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "results")
        self.assertEqual(len(payload["offers"]), 1)
        offer = payload["offers"][0]
        self.assertEqual(offer["departure_date"], "2027-02-08")
        self.assertEqual(offer["return_date"], "2027-02-09")
        self.assertEqual(offer["total_price_twd"], 16780)
        self.assertEqual(payload["failed_dates"], ["2027-02-09"])

    async def test_real_http_second_query_hits_cache(self) -> None:
        first = await self.client.get(QUERY_PATH, params=QUERY_PARAMS)
        second = await self.client.get(QUERY_PATH, params=QUERY_PARAMS)
        self.assertEqual(first.content, second.content)
        self.assertEqual(len(self.provider.plans), 1)
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_real_http_parameters_override_config_conditions(self) -> None:
        params = dict(QUERY_PARAMS)
        params["destination"] = " kix "
        response = await self.client.get(QUERY_PATH, params=params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "results")
        plan = self.provider.plans[-1]
        self.assertEqual(plan.destination, "KIX")
        self.assertEqual(plan.trip_days, 2)
        self.assertEqual(
            plan.departure_dates, (date(2027, 2, 8), date(2027, 2, 9))
        )
        self.assertEqual(self.store.search_count(NOW.date()), 1)

    async def test_real_http_rejects_bad_token_before_searching(self) -> None:
        response = await self.client.get(
            QUERY_PATH,
            params=QUERY_PARAMS,
            headers={"Authorization": "Bearer wrong"},
        )
        self.assertEqual(response.status_code, 401)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.port}"
        ) as plain_client:
            response = await plain_client.get(QUERY_PATH, params=QUERY_PARAMS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(len(self.provider.plans), 0)

    async def test_real_http_invalid_params_return_400_without_search(self) -> None:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.port}"
        ) as client:
            response = await client.get(
                QUERY_PATH,
                params={"trip_days": "abc"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["error"], "invalid_query_parameters")
        self.assertEqual(body["field"], "trip_days")
        self.assertEqual(len(self.provider.plans), 0)
        self.assertEqual(self.store.search_count(NOW.date()), 0)

    async def test_real_http_removes_old_query_endpoint(self) -> None:
        response = await self.client.get("/query", params=QUERY_PARAMS)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(len(self.provider.plans), 0)

    async def test_real_http_does_not_send_line_messages(self) -> None:
        await self.client.get(QUERY_PATH, params=QUERY_PARAMS)
        self.assertEqual(self.line.replies, [])
        self.assertEqual(self.line.pushes, [])


class ExploreFlightsPriceUnconfiguredTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_http_fails_closed_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = make_settings(root, query_token="")
            store = NotificationStore(root / "state.sqlite3")
            provider = FakeFlightProvider()
            app = create_app(
                settings,
                provider=provider,
                line_client=FakeLineClient(),
                store=store,
                start_scheduler=False,
                clock=lambda: NOW,
            )
            server, task, port = await _start_server(app)
            try:
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}"
                ) as client:
                    response = await client.get(
                        QUERY_PATH,
                        params={"trip_days": "abc"},
                        headers={"Authorization": f"Bearer {TOKEN}"},
                    )
                self.assertEqual(response.status_code, 503)
                self.assertIn("HTTP_QUERY_TOKEN", response.json()["error"])
            finally:
                await _stop_server(server, task)
                store.close()
            self.assertEqual(len(provider.plans), 0)


if __name__ == "__main__":
    unittest.main()
