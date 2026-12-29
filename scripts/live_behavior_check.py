#!/usr/bin/env python3
"""Manual live behavior check for the single-route Google Flights bot.

This is intentionally not discovered by unittest: it uses the real Google
Flights endpoint. Run it from the repo root after installing dependencies:

    .venv/bin/python scripts/live_behavior_check.py
    .venv/bin/python scripts/live_behavior_check.py --check-fallback

It creates a temp config and SQLite database, runs one daily search for the
dynamic default single round-trip date pair (tomorrow departure, +7 days
return), checks the recorded LINE payloads (daily push uses the default
result limit 5: 1 message of up to 5 offers) for two registered users (seeded through the
one-time legacy env import), and verifies the same-day cache without sending a
real LINE message. The query-endpoint check serves GET /explore-flights-price
over a real HTTP socket with the real Google provider injected directly
(bypassing RoutingFlightProvider) to validate the Google transport/parser
payload; default source routing (Skyscanner) is covered by
scripts/live_skyscanner_check.py and tests/test_skyscanner_behavior.py.

Requires Playwright Chromium (`python -m playwright install chromium`; an
optional `TRAVEL_BOT_CHROME_PATH` override is supported) and network access to
Google Flights. The default transport signs requests with a short-lived raw
offline browser subprocess then uses pure HTTP RPCs; signature rejection or
signing failure refreshes once and falls back to a Playwright full-page fetch.
If the browser/signing path is unavailable or Google serves a verification
page, the provider returns an error (not no_results); this script reports the
failed live check rather than claiming success.

`--check-fallback` additionally forces the offline signer to keep failing (both
before and after the refresh attempt, with dynamic dates) to verify the provider
refreshes and falls back to a Playwright full-page fetch; it may be skipped when
Google is rate-limiting live requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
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
from travelbot.google_flights_provider import (
    GoogleFlightsHttpTransport,
    GoogleFlightsProvider,
)
from travelbot.google_flights_signing import (
    GoogleFlightsSigner,
    GoogleFlightsSigningError,
)
from travelbot.models import (
    DateSearchResult,
    SearchCriteria,
    UserSearchSettings,
)
from travelbot.service import TravelBotService
from travelbot.store import NotificationStore


TAIPEI = ZoneInfo("Asia/Taipei")
NOW = datetime.now(TAIPEI).replace(hour=9, minute=0, second=0, microsecond=0)
BASE_CONFIG = {
    "timezone": "Asia/Taipei",
    "origin": "TPE",
    "destination": "FUK",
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
        _message_objects(
            messages, settings_url_factory=_test_settings_url
        )
        self.replies.extend((target.key, message) for message in messages)

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        _message_objects(
            messages, settings_url_factory=_test_settings_url
        )
        self.pushes.extend((user, message) for message in messages)


class RecordingProvider:
    """Delegates to the real provider, recording the criteria and results."""

    def __init__(self, inner: GoogleFlightsProvider) -> None:
        self.inner = inner
        self.plans: list[SearchCriteria] = []
        self.max_stops_calls: list[int | None] = []
        self.results: tuple[DateSearchResult, ...] = ()

    @property
    def configured(self) -> bool:
        return self.inner.configured

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]:
        self.plans.append(criteria)
        self.max_stops_calls.append(max_stops)
        self.results = await self.inner.search(
            criteria, now=now, max_stops=max_stops
        )
        return self.results

    async def close(self) -> None:
        await self.inner.close()


def write_config(root: Path, **overrides: object) -> Path:
    config = dict(BASE_CONFIG)
    config.update(overrides)
    path = root / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _test_settings_url() -> str:
    return "https://line.example.test/line/settings#token=test-token"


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

    rendered = _message_objects(
        (message,), settings_url_factory=_test_settings_url
    )[0]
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
            environ={
                "LINE_ALLOWED_USER_IDS": "U-a,U-b",
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
            },
        )
        store = NotificationStore(settings.state_path)
        provider = RecordingProvider(
            GoogleFlightsProvider(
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
            # Seed through the same bundle API the settings page uses, with
            # config-equal values, so the run keeps using the default criteria.
            bundle_start, bundle_end = default_date_range(NOW.date())
            for user in ("U-a", "U-b"):
                store.save_web_settings_bundle(
                    f"line:{user}",
                    destination=settings.destination,
                    date_start=bundle_start,
                    date_end=bundle_end,
                    airlines=None,
                    notify_enabled=True,
                    notify_time="09:00",
                    notify_start_date=NOW.date(),
                    now=NOW,
                    source="google",
                )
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
    assert default_start == NOW.date() + timedelta(days=1)
    assert default_end == default_start + timedelta(days=7)
    assert plan.date_start == default_start
    assert plan.date_end == default_end
    if result.status not in {"notified", "notified_partial"}:
        return False
    pushes_by_user: dict[str, list[Message]] = {}
    for recipient, message in line.pushes:
        pushes_by_user.setdefault(recipient, []).append(message)
    assert set(pushes_by_user) == {"U-a", "U-b"}
    assert pushes_by_user["U-a"] == pushes_by_user["U-b"]
    messages = pushes_by_user["U-a"]
    assert len(messages) == 1
    all_offers = []
    for message in messages:
        assert isinstance(message, CarouselMessage)
        assert 1 <= len(message.offers) <= 5
        all_offers.extend(message.offers)
    assert 1 <= len(all_offers) <= 5
    assert {
        (offer.departure_date, offer.return_date) for offer in all_offers
    } == {(default_start, default_end)}
    assert all(
        not plan.airlines or offer.airline_code in plan.airlines
        for offer in all_offers
    )
    prices = [offer.total_price_twd for offer in all_offers]
    assert prices == sorted(prices)
    for message in messages:
        text = message_text(message)
        for expected in ("TPE ⇄ FUK", "去程", "回程", "來回總價", "查看 Google Flights"):
            assert expected in text, expected
        assert "部分日期查價失敗" not in text
    print(
        f"carousel: {len(messages)} message(s), {len(all_offers)} offers, "
        f"prices={prices}"
    )
    print(message_text(messages[0])[:500])
    return True


async def run_immediate_live() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={
                "LINE_ALLOWED_USER_IDS": "U-test",
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
            },
        )
        store = NotificationStore(settings.state_path)
        provider = RecordingProvider(
            GoogleFlightsProvider(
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
            store.save_user_search_settings(
                "line:U-test",
                UserSearchSettings(source="google"),
                NOW,
            )
            await service.handle_immediate_query(
                ReplyTarget("reply-1"), Recipient(LINE_CHANNEL, "U-test")
            )
            first_calls = len(provider.plans)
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
    assert all("TPE ⇄ FUK" in message_text(message) for message in delivered)
    # Default personal result_limit is 5: one carousel with at most 5 offers.
    assert len(delivered) == 1
    assert 1 <= sum(len(message.offers) for message in delivered) <= 5
    assert second.status == "results"
    assert third.status == "results"
    assert fourth.status == "results"
    # One provider call per cache miss with the default unrestricted max_stops;
    # cached repeats must not add provider calls.
    assert first_calls == 1
    assert len(provider.plans) == 1
    assert provider.max_stops_calls == [None]
    return True


class PlanOnlyProvider:
    configured = True

    def __init__(self) -> None:
        self.plans: list[SearchCriteria] = []

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]:
        self.plans.append(criteria)
        return (
            DateSearchResult(
                departure_date=criteria.date_start,
                return_date=criteria.date_end,
                status="no_results",
            ),
        )

    async def close(self) -> None:
        return None


async def run_past_dates_live() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={
                "LINE_ALLOWED_USER_IDS": "U-test",
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
            },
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
        provider = PlanOnlyProvider()
        line = RecordingLine()
        service = TravelBotService(
            settings,
            provider,
            TransportRouter({LINE_CHANNEL: line}),
            store,
            clock=lambda: NOW,
        )
        try:
            # Enable notify through the bundle API, echoing the stored past
            # date range (plus config-equal destination/airlines) so the
            # effective criteria stay exactly what the stored overrides give.
            store.save_web_settings_bundle(
                "line:U-test",
                destination=settings.destination,
                date_start=date(2020, 1, 1),
                date_end=date(2020, 1, 14),
                airlines=None,
                notify_enabled=True,
                notify_time="09:00",
                notify_start_date=NOW.date(),
                now=NOW,
            )
            result = await service.run_daily_search(NOW)
            stored = store.get_user_search_settings("line:U-test")
        finally:
            store.close()
    print(
        f"past-dates result: {result.status}, provider_calls={len(provider.plans)}, "
        f"shifted={stored.date_start}..{stored.date_end}"
    )
    assert result.status == "no_matches"
    # No direct-to-transfer fallback: no_results makes exactly one provider call.
    assert len(provider.plans) == 1
    shifted_start = NOW.date() + timedelta(days=1)
    shifted_end = shifted_start + (date(2020, 1, 14) - date(2020, 1, 1))
    assert provider.plans[0].date_start == shifted_start
    assert provider.plans[0].date_end == shifted_end
    assert stored.date_start == shifted_start
    assert stored.date_end == shifted_end
    assert line.pushes == []
    return True


def run_invalid_config() -> bool:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        for overrides in (
            {"trip_days": 6},
            {"schedule": {"daily_at": "09:00"}},
            {"daily_at": "09:00"},
            {"daily_search_limit": 40},
            {"date_start": "2027-02-08", "date_end": "2027-02-22"},
        ):
            path = write_config(root, **overrides)
            try:
                load_settings(
                    path,
                    environ={
                        "PUBLIC_BASE_URL": "https://line-settings.example.test"
                    },
                )
            except ConfigurationError as error:
                print(f"invalid config rejected: {error}")
            else:
                return False
        for value in ("", "http://example.test", "https://example.test/path"):
            try:
                load_settings(
                    write_config(root),
                    environ={"PUBLIC_BASE_URL": value},
                )
            except ConfigurationError as error:
                print(f"invalid PUBLIC_BASE_URL rejected: {error}")
            else:
                return False
    return True


class _CaptureLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _raise_signer_failure(*args, **kwargs):
    raise GoogleFlightsSigningError("forced live signer failure")


async def run_forced_fallback_live() -> bool:
    """Force signer failure and verify the Playwright full-page fallback."""
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        settings = load_settings(
            write_config(root),
            environ={
                "PUBLIC_BASE_URL": "https://line-settings.example.test"
            },
        )
        signer = GoogleFlightsSigner(sign_func=_raise_signer_failure)
        transport = GoogleFlightsHttpTransport(signer=signer)
        provider = GoogleFlightsProvider(
            transport=transport,
            request_interval_seconds=1.5,
            retry_delay_seconds=3.0,
            max_attempts=1,
        )
        start_date, end_date = default_date_range(NOW.date())
        criteria = SearchCriteria(
            origin=settings.origin,
            destination=settings.destination,
            date_start=start_date,
            date_end=end_date,
            airlines=(),
        )
        logger = logging.getLogger("travelbot.google_flights_provider")
        previous_level = logger.level
        handler = _CaptureLogHandler()
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            results = await provider.search(criteria, now=NOW, max_stops=None)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
            await provider.close()
    if not results:
        print("forced-fallback live: no results returned")
        return False
    result = results[0]
    saw_fallback = any(
        "playwright_fallback reason=signer_unavailable" in message
        for message in handler.messages
    )
    print(
        f"forced-fallback live: status={result.status} "
        f"offers={len(result.offers)} saw_fallback={saw_fallback}"
    )
    return result.status == "ok" and bool(result.offers) and saw_fallback


def validate_query_live_attempts(
    *,
    status: str,
    first_calls: int,
    max_stops_calls: list[int | None],
) -> None:
    """Check expected provider attempts for the live query smoke run."""
    # The 429 rate-limit path returns an error payload, never a 200 status,
    # and the smoke run's fresh DB cannot reach the limit anyway.
    assert status in {
        "results",
        "no_results",
        "unconfigured",
        "error",
    }, status
    if status == "results":
        # First request: one provider call with default unrestricted max_stops;
        # second request is a same-day cache hit (no extra call).
        assert first_calls == 1
        assert max_stops_calls == [None]
    elif status in {"no_results", "error"}:
        # First request makes one call; the outcome is not cached so the
        # second request makes one more call, still with default unrestricted.
        assert first_calls == 1
        assert max_stops_calls == [None, None]
    else:
        assert first_calls == 0
        assert max_stops_calls == []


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
                "PUBLIC_BASE_URL": "https://line-settings.example.test",
            },
        )
        store = NotificationStore(settings.state_path)
        provider = RecordingProvider(
            GoogleFlightsProvider(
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
                    params={"airlines": "C1X"},
                    headers=auth_headers,
                )
                old_endpoint = await client.get("/query", headers=auth_headers)
                started = time.perf_counter()
                first = await client.get(
                    query_path,
                    params={"trip_days": "6"},
                    headers=auth_headers,
                )
                cold_seconds = time.perf_counter() - started
                first_calls = len(provider.plans)
                second = await client.get(query_path, headers=auth_headers)
        finally:
            server.should_exit = True
            await server_task
            store.close()

    assert rejected.status_code == 401, rejected.status_code
    assert invalid.status_code == 400, invalid.status_code
    assert invalid.json()["error"] == "invalid_query_parameters"
    assert invalid.json()["field"] == "airlines"
    assert old_endpoint.status_code == 404, old_endpoint.status_code
    assert first.status_code == 200, first.status_code
    assert second.status_code == 200, second.status_code
    payload = first.json()
    status = payload["status"]
    validate_query_live_attempts(
        status=status,
        first_calls=first_calls,
        max_stops_calls=provider.max_stops_calls,
    )
    if status == "results":
        assert first.json() == second.json(), "same-day cache should be identical"
    assert line.replies == [] and line.pushes == []
    offers = payload["offers"]
    assert len(offers) <= 25
    default_start, default_end = default_date_range(NOW.date())
    for offer in offers:
        assert offer["departure_date"] == default_start.isoformat()
        assert offer["return_date"] == default_end.isoformat()
        assert isinstance(offer["total_price_twd"], int)
        assert offer["airline_code"] or offer["airline"]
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
    if "--check-fallback" in sys.argv[1:]:
        checks.append(("fallback-live", await run_forced_fallback_live()))
    print("\nchecks:")
    for name, ok in checks:
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
    return 0 if all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
