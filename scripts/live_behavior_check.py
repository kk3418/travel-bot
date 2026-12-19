#!/usr/bin/env python3
"""Manual live behavior check for the single-route Google Flights bot.

This is intentionally not discovered by unittest: it uses the real Google
Flights endpoint. Run it from the repo root after installing dependencies:

    .venv/bin/python scripts/live_behavior_check.py

It creates a temp config and SQLite database, runs one full-travel-window
daily search (default 14-day window, 9 departure dates for trip_days=6),
checks the recorded LINE payloads for two registered users (seeded through the
one-time legacy env import), and verifies the
same-day cache without sending a real LINE message. The query-endpoint check
serves GET /explore-flights-price over a real HTTP socket with the real
provider.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import uvicorn

from travelbot.api import create_app
from travelbot.bot.base import (
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TransportRouter,
)
from travelbot.bot.line import _message_objects, compose_carousel
from travelbot.bot.message import CarouselMessage, Message
from travelbot.config import ConfigurationError, load_settings
from travelbot.criteria import default_date_range
from travelbot.fast_flights_provider import FastFlightsProvider
from travelbot.models import (
    DateSearchResult,
    SearchPlan,
    UserSearchSettings,
)
from travelbot.service import TravelBotService
from travelbot.store import NotificationStore


TAIPEI = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=TAIPEI)
BASE_CONFIG = {
    "timezone": "Asia/Taipei",
    "schedule": {"daily_at": "09:00"},
    "origin": "TPE",
    "destination": "FUK",
    "trip_days": 6,
    "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
    "state_file": "data/behavior-check.sqlite3",
}


class RecordingLine:
    configured = True

    def __init__(self) -> None:
        self.replies: list[tuple[str, Message]] = []
        self.pushes: list[tuple[str, Message]] = []

    def compose(self, outcome: object) -> tuple[Message, ...]:
        return compose_carousel(outcome)  # type: ignore[arg-type]

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None:
        _message_objects(messages)
        self.replies.extend((target.key, message) for message in messages)

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        _message_objects(messages)
        self.pushes.extend((user, message) for message in messages)


class RecordingProvider:
    """Delegates to the real provider, recording the plan and per-date results."""

    def __init__(self, inner: FastFlightsProvider) -> None:
        self.inner = inner
        self.plans: list[SearchPlan] = []
        self.results: tuple[DateSearchResult, ...] = ()

    @property
    def configured(self) -> bool:
        return self.inner.configured

    async def search(
        self, plan: SearchPlan, *, now: datetime
    ) -> tuple[DateSearchResult, ...]:
        self.plans.append(plan)
        self.results = await self.inner.search(plan, now=now)
        return self.results

    async def close(self) -> None:
        await self.inner.close()


def write_config(root: Path, **overrides: object) -> Path:
    config = dict(BASE_CONFIG)
    config.update(overrides)
    path = root / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def message_text(message: Message) -> str:
    parts: list[str] = []

    def collect(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"text", "label", "uri"} and isinstance(value, str):
                    parts.append(value)
                else:
                    collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    rendered = _message_objects((message,))[0]
    if rendered.get("type") == "text":
        parts.append(rendered["text"])
    else:
        parts.append(rendered["altText"])
        collect(rendered["contents"])
    return " ".join(parts)


async def run_daily_live() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={"LINE_ALLOWED_USER_IDS": "U-a,U-b"},
        )
        store = NotificationStore(settings.state_path)
        provider = RecordingProvider(
            FastFlightsProvider(
                request_interval_seconds=1.5,
                retry_delay_seconds=3.0,
                max_attempts=2,
            )
        )
        line = RecordingLine()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter({LINE_CHANNEL: line}),
            store,
            clock=lambda: NOW,
        )
        try:
            result = await service.run_daily_search(NOW)
        finally:
            store.close()

    print(f"daily result: {result.status}, matches={result.matches}")
    for item in provider.results:
        print(
            f"  {item.departure_date} {item.status} "
            f"offers={[(o.airline_code, o.total_price_twd) for o in item.offers[:3]]}"
        )
    if not provider.results:
        return result.status == "no_matches"
    plan = provider.plans[0]
    default_start, default_end = default_date_range(NOW.date())
    assert default_start == date(2026, 12, 15)
    assert default_end == date(2026, 12, 28)
    assert plan.departure_dates[0] == default_start
    assert plan.departure_dates[-1] == default_end - timedelta(days=5)
    assert plan.return_date(plan.departure_dates[0]) == default_start + timedelta(days=5)
    assert plan.return_date(plan.departure_dates[-1]) == default_end
    if result.status not in {"notified", "notified_partial"}:
        return False
    assert len(line.pushes) == 2
    assert [recipient for recipient, _ in line.pushes] == ["U-a", "U-b"]
    assert line.pushes[0][1] == line.pushes[1][1]
    message = line.pushes[0][1]
    assert message.offers
    assert len(message.offers) <= 8
    assert len({offer.departure_date for offer in message.offers}) == len(
        message.offers
    )
    assert all(offer.airline_code in plan.airlines for offer in message.offers)
    prices = [offer.total_price_twd for offer in message.offers]
    assert prices == sorted(prices)
    text = message_text(message)
    for expected in ("TPE ⇄ FUK", "去程", "回程", "來回總價", "查看 Google Flights"):
        assert expected in text, expected
    print(f"carousel: {len(message.offers)} offers, prices={prices}")
    print(text[:500])
    return True


async def run_immediate_live() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={"LINE_ALLOWED_USER_IDS": "U-test"},
        )
        store = NotificationStore(settings.state_path)
        provider = RecordingProvider(
            FastFlightsProvider(
                request_interval_seconds=1.5,
                retry_delay_seconds=3.0,
                max_attempts=2,
            )
        )
        line = RecordingLine()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter({LINE_CHANNEL: line}),
            store,
            clock=lambda: NOW,
        )
        try:
            await service.handle_immediate_query(
                ReplyTarget("reply-1"), Recipient(LINE_CHANNEL, "U-test")
            )
            second = await service.search(manual=True)
            third = await service.search(manual=True)
            fourth = await service.search(manual=True)
        finally:
            store.close()

    print(
        "immediate cache:",
        second.status,
        third.status,
        fourth.status,
        f"provider_calls={len(provider.plans)}",
    )
    assert len(line.replies) == 1, "immediate query should send one ACK reply"
    assert line.replies[0][1].text == "查詢中，完成後會再傳送結果。"
    delivered = [
        message for _, message in line.pushes if isinstance(message, CarouselMessage)
    ]
    assert delivered, "immediate query did not push a result"
    assert any("TPE ⇄ FUK" in message_text(message) for message in delivered)
    assert second.status == "results"
    assert third.status == "results"
    assert fourth.status == "results"
    assert len(provider.plans) == 1
    return True


async def run_past_dates_live() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={"LINE_ALLOWED_USER_IDS": "U-test"},
        )
        store = NotificationStore(settings.state_path)
        store.save_user_search_settings(
            "line:U-test",
            UserSearchSettings(
                date_start=date(2020, 1, 1),
                date_end=date(2020, 1, 14),
            ),
            NOW,
        )
        provider = RecordingProvider(
            FastFlightsProvider(request_interval_seconds=0, retry_delay_seconds=0)
        )
        line = RecordingLine()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter({LINE_CHANNEL: line}),
            store,
            clock=lambda: NOW,
        )
        try:
            result = await service.run_daily_search(NOW)
        finally:
            store.close()
    print(f"past-dates result: {result.status}, provider_calls={len(provider.plans)}")
    assert result.status == "no_matches"
    assert provider.plans == []
    assert line.pushes == []
    return True


def run_invalid_config() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        for overrides in (
            {"trip_days": 1, "airlines": ["CI", "CAL"]},
            {"trip_days": 15},
            {"daily_search_limit": 0},
            {"date_start": "2027-02-08", "date_end": "2027-02-22"},
        ):
            path = write_config(root, **overrides)
            try:
                load_settings(path, environ={})
            except ConfigurationError as error:
                print(f"invalid config rejected: {error}")
            else:
                return False
    return True


async def run_query_live() -> bool:
    """Serve GET /explore-flights-price on a real socket with the real provider.

    The LINE client stays a recorder, the store is a temp SQLite file, and
    the query token is set only for this check, so nothing reaches the
    production service or a real LINE user.
    """
    token = "live-query-token-check"
    query_path = "/explore-flights-price"
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={
                "LINE_ALLOWED_USER_IDS": "U-a,U-b",
                "HTTP_QUERY_TOKEN": token,
            },
        )
        store = NotificationStore(settings.state_path)
        provider = RecordingProvider(
            FastFlightsProvider(
                request_interval_seconds=1.5,
                retry_delay_seconds=3.0,
                max_attempts=2,
            )
        )
        line = RecordingLine()
        app = create_app(
            settings,
            provider=provider,
            transport=line,
            store=store,
            start_scheduler=False,
            clock=lambda: NOW,
        )
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
        server = uvicorn.Server(config)
        server_task = asyncio.create_task(server.serve())
        loop = asyncio.get_event_loop()
        deadline = loop.time() + 10.0
        while not server.started:
            if loop.time() > deadline:
                raise AssertionError("uvicorn did not start within timeout")
            await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            auth_headers = {"Authorization": f"Bearer {token}"}
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=180.0
            ) as client:
                rejected = await client.get(query_path)
                invalid = await client.get(
                    query_path,
                    params={"trip_days": "abc"},
                    headers=auth_headers,
                )
                old_endpoint = await client.get("/query", headers=auth_headers)
                started = time.perf_counter()
                first = await client.get(query_path, headers=auth_headers)
                cold_seconds = time.perf_counter() - started
                second = await client.get(query_path, headers=auth_headers)
        finally:
            server.should_exit = True
            await server_task
            store.close()

    assert rejected.status_code == 401, rejected.status_code
    assert invalid.status_code == 400, invalid.status_code
    assert invalid.json()["error"] == "invalid_query_parameters"
    assert invalid.json()["field"] == "trip_days"
    assert old_endpoint.status_code == 404, old_endpoint.status_code
    assert first.status_code == 200, first.status_code
    assert second.status_code == 200, second.status_code
    payload = first.json()
    status = payload["status"]
    assert status in {
        "results",
        "no_results",
        "quota_exhausted",
        "unconfigured",
        "error",
    }, status
    assert first.json() == second.json(), "same-day cache should be identical"
    assert len(provider.plans) == 1, "second query should hit the cache"
    assert line.replies == [] and line.pushes == []
    offers = payload["offers"]
    for offer in offers:
        date.fromisoformat(offer["departure_date"])
        date.fromisoformat(offer["return_date"])
        assert isinstance(offer["total_price_twd"], int)
        assert offer["airline_code"]
    print(
        f"query-live: status={status} offers={len(offers)} "
        f"failed_dates={len(payload['failed_dates'])} "
        f"cold_seconds={cold_seconds:.1f} provider_calls={len(provider.plans)}"
    )
    if offers:
        cheapest = min(offers, key=lambda offer: offer["total_price_twd"])
        print(
            "  cheapest:",
            cheapest["departure_date"],
            cheapest["airline"],
            f"NT${cheapest['total_price_twd']:,}",
        )
    return True


async def main() -> int:
    checks = []
    checks.append(("daily-live", await run_daily_live()))
    checks.append(("immediate-live", await run_immediate_live()))
    checks.append(("past-dates", await run_past_dates_live()))
    checks.append(("invalid-config", run_invalid_config()))
    checks.append(("query-live", await run_query_live()))
    print("\nchecks:")
    for name, ok in checks:
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
    return 0 if all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
