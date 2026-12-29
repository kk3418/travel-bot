from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import itertools
from collections.abc import Callable
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.bot.base import LINE_CHANNEL, Recipient, ReplyTarget, TransportRouter
from travelbot.bot.line import LineApiError, _message_objects, compose_carousel
from travelbot.bot.message import CarouselMessage, Message, StatusMessage
from travelbot.bot.telegram import TelegramApiError, compose_telegram, message_payloads
from travelbot.config import RateLimitSettings, Settings
from travelbot.models import (
    DateSearchResult,
    FlightOffer,
    SearchCriteria,
)
from travelbot.store import NotificationStore

# Two deliberately different fixed clocks shared by the suites. Most tests
# pin 2026-12-14; the web-api/web-auth suites pin 2026-12-23. The values are
# intentionally NOT unified: tests assert behavior around their own date.
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
NOW_LATER = datetime(2026, 12, 23, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def sign_line_webhook(body: bytes, secret: str) -> dict[str, str]:
    """LINE webhook request headers carrying the HMAC signature of ``body``."""
    signature = base64.b64encode(
        hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    ).decode("ascii")
    return {
        "x-line-signature": signature,
        "content-type": "application/json",
    }


def make_settings(
    root: Path,
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    daily_search_limit: int = 10,
    telegram_bot_token: str = "",
    query_token: str = "",
    public_base_url: str = "https://line-settings.example.test",
    legacy_line_user_ids: tuple[str, ...] = (),
    legacy_telegram_chat_ids: tuple[str, ...] = (),
    rate_limit_max_queries: int = 10,
    rate_limit_window_minutes: int = 60,
) -> Settings:
    return Settings(
        root=root,
        timezone=ZoneInfo("Asia/Taipei"),
        origin=origin,
        destination=destination,
        daily_search_limit=daily_search_limit,
        state_path=root / "state.sqlite3",
        line_channel_secret="test-channel-secret",
        line_channel_access_token="test-token",
        telegram_bot_token=telegram_bot_token,
        query_token=query_token,
        public_base_url=public_base_url,
        legacy_line_user_ids=legacy_line_user_ids,
        legacy_telegram_chat_ids=legacy_telegram_chat_ids,
        rate_limit=RateLimitSettings(
            max_queries=rate_limit_max_queries,
            window_minutes=rate_limit_window_minutes,
        ),
    )


def line_recipient(user_id: str) -> Recipient:
    return Recipient(LINE_CHANNEL, user_id)


def register_recipients(
    store: NotificationStore,
    *,
    line: tuple[str, ...] = (),
    telegram: tuple[str, ...] = (),
    now: datetime,
) -> None:
    """Seed the SQLite recipient registry directly (bypassing webhook events)."""
    for user_id in line:
        store.register_recipient("line", user_id, now)
    for chat_id in telegram:
        store.register_recipient("telegram", chat_id, now)


def seed_notify_setting(
    store: NotificationStore,
    key: str,
    daily_time: str,
    start_date: date,
    now: datetime,
    *,
    result_limit: int | None = None,
) -> None:
    """Enable one user's stored notify setting without touching search settings.

    Test-only replacement for the removed ``NotificationStore.save_notify_setting``:
    the same upsert SQL, so the seeded row is identical. Production persists
    notify settings only through ``save_web_settings_bundle``, which also
    writes search settings; tests that stage a notify opt-in must not perturb
    the user's search settings, so they seed the row directly.
    """
    with store._lock:
        store._connection.execute(
            """
            INSERT INTO user_notify_settings(
                user_id, enabled, daily_time, start_date, updated_at
            ) VALUES (?, 1, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                enabled = 1,
                daily_time = excluded.daily_time,
                start_date = excluded.start_date,
                updated_at = excluded.updated_at
            """,
            (key, daily_time, start_date.isoformat(), now.isoformat()),
        )
        if result_limit is not None:
            store._connection.execute(
                """
                INSERT INTO user_push_settings(
                    user_id, result_limit, updated_at
                ) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    result_limit = excluded.result_limit,
                    updated_at = excluded.updated_at
                """,
                (key, result_limit, now.isoformat()),
            )


def remove_notify_setting(store: NotificationStore, key: str) -> None:
    """Disable one user's notify setting, keeping today's daily-push state.

    Test-only replacement for the removed ``NotificationStore.disable_notify``:
    the same DELETE the settings bundle's ``notify_enabled=False`` branch
    performs, staged directly so the user's search settings stay untouched.
    """
    with store._lock:
        store._connection.execute(
            "DELETE FROM user_notify_settings WHERE user_id = ?",
            (key,),
        )


def clear_notify_and_today_push_state(
    store: NotificationStore, key: str, local_date: date
) -> None:
    """Clear the notify row and only today's daily-push state.

    Test-only replacement for the removed ``NotificationStore.clear_notify_setting``
    (the store side of the former ``POST /api/line-web/reset``): same deletes,
    same single transaction. Used to stage the "user reset their settings"
    scenario in notify-repush tests.
    """
    with store._lock:
        store._connection.execute("BEGIN IMMEDIATE")
        try:
            store._connection.execute(
                "DELETE FROM user_notify_settings WHERE user_id = ?",
                (key,),
            )
            store._connection.execute(
                """
                DELETE FROM user_daily_push_state
                WHERE user_id = ? AND local_date = ?
                """,
                (key, local_date.isoformat()),
            )
            store._connection.execute("COMMIT")
        except Exception:
            store._connection.execute("ROLLBACK")
            raise


def line_router(line: "FakeLineClient") -> TransportRouter:
    """Wrap a single LINE transport in a router (the common test setup)."""
    return TransportRouter({LINE_CHANNEL: line})


def make_criteria(
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    date_start: date = date(2027, 2, 8),
    date_end: date = date(2027, 2, 13),
    airlines: tuple[str, ...] = (),
) -> SearchCriteria:
    return SearchCriteria(
        origin=origin,
        destination=destination,
        date_start=date_start,
        date_end=date_end,
        airlines=airlines,
    )


def make_offer(
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    departure_date: date = date(2027, 2, 8),
    return_date: date = date(2027, 2, 13),
    airline: str = "台灣虎航",
    airline_code: str = "IT",
    departure_time: time = time(8, 30),
    arrival_time: time = time(12, 0),
    duration_minutes: int = 210,
    total_price_twd: int = 16780,
    booking_url: str = "https://www.google.com/travel/flights/search?tfs=test",
    source: str = "Google Flights",
    queried_at: datetime | None = None,
    stops: int = 0,
    airline_tag: str = "",
    return_departure_time: time | None = None,
    return_arrival_time: time | None = None,
    return_duration_minutes: int | None = None,
) -> FlightOffer:
    return FlightOffer(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        airline=airline,
        airline_code=airline_code,
        airline_tag=airline_tag,
        departure_time=departure_time,
        arrival_time=arrival_time,
        duration_minutes=duration_minutes,
        return_departure_time=return_departure_time,
        return_arrival_time=return_arrival_time,
        return_duration_minutes=return_duration_minutes,
        total_price_twd=total_price_twd,
        booking_url=booking_url,
        source=source,
        queried_at=queried_at or NOW,
        stops=stops,
    )


def make_date_result(
    departure_date: date,
    *,
    return_date: date | None = None,
    status: str = "ok",
    offers: tuple[FlightOffer, ...] = (),
    error_message: str | None = None,
) -> DateSearchResult:
    return DateSearchResult(
        departure_date=departure_date,
        return_date=return_date or departure_date,
        status=status,  # type: ignore[arg-type]
        offers=offers,
        error_message=error_message,
    )


class FakeFlightProvider:
    def __init__(
        self,
        results: tuple[DateSearchResult, ...] | None = None,
        *,
        configured: bool = True,
        error: Exception | None = None,
        results_by_max_stops: dict[int | None, tuple[DateSearchResult, ...]] | None = None,
        errors_by_max_stops: dict[int | None, Exception] | None = None,
    ) -> None:
        self.results = results
        self.configured = configured
        self.error = error
        self.results_by_max_stops = dict(results_by_max_stops or {})
        self.errors_by_max_stops = dict(errors_by_max_stops or {})
        self.plans: list[SearchCriteria] = []
        self.nows: list[datetime] = []
        self.max_stops_calls: list[int | None] = []

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]:
        self.plans.append(criteria)
        self.nows.append(now)
        self.max_stops_calls.append(max_stops)
        error = self.errors_by_max_stops.get(max_stops, self.error)
        if error is not None:
            raise error
        if max_stops in self.results_by_max_stops:
            return self.results_by_max_stops[max_stops]
        if self.results is not None:
            return self.results
        return (make_date_result(criteria.date_start),)


class BlockingProvider:
    """Provider that parks a chosen call until ``release`` is set.

    ``block_on_call`` is the 1-based call number that waits on the
    ``release`` event (``None`` blocks every call; once ``release`` is set
    later calls return immediately). ``result_factory`` maps the criteria
    to the results tuple returned after the wait. ``plans`` records every
    call's criteria, ``started`` fires on the first call, and a cancelled
    wait sets ``cancelled`` before re-raising. The four former per-file
    variants differ only in which call blocks and what is returned, hence
    the two parameters.
    """

    configured = True

    def __init__(
        self,
        result_factory: Callable[[SearchCriteria], object] | None = None,
        *,
        block_on_call: int | None = 1,
    ) -> None:
        self.result_factory = result_factory or (
            lambda criteria: (
                make_date_result(criteria.date_start, status="no_results"),
            )
        )
        self.block_on_call = block_on_call
        self.plans: list[SearchCriteria] = []
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ):
        self.calls += 1
        self.plans.append(criteria)
        self.started.set()
        if self.block_on_call is None or self.calls == self.block_on_call:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        return self.result_factory(criteria)


class FakeLineClient:
    def __init__(self, configured: bool = True) -> None:
        self.configured = configured
        self.replies: list[tuple[str, Message]] = []
        self.pushes: list[tuple[str, Message]] = []
        self.reply_requests: list[tuple[str, tuple[Message, ...]]] = []
        self.push_requests: list[tuple[str, tuple[Message, ...]]] = []
        self.fail_reply_request_at: int | None = None
        self.fail_push_request_at: int | None = None
        self.fail_all_push_requests = False
        self.reply_event = asyncio.Event()
        self.push_event = asyncio.Event()
        self._token_counter = itertools.count(1)
        self.rendered_reply_requests: list[list[dict[str, object]]] = []
        self.rendered_push_requests: list[list[dict[str, object]]] = []

    def compose(self, outcome: object) -> tuple[Message, ...]:
        return compose_carousel(outcome)  # type: ignore[arg-type]

    def _render(
        self, user_id: str, messages: tuple[Message, ...]
    ) -> list[dict[str, object]]:
        def next_url() -> str:
            return (
                "https://line-settings.example.test/line/settings"
                f"#token=test-{user_id}-{next(self._token_counter)}"
            )

        return _message_objects(messages, settings_url_factory=next_url)

    def _target_key(self, target: ReplyTarget) -> str:
        return target.key

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None:
        # Enforce the same limits as the real client (message count, text
        # length, altText, flex JSON size) so service-level tests cannot
        # "deliver" messages LINE would reject.
        user_id = target.user_id or "U-test"
        rendered = self._render(user_id, messages)
        key = self._target_key(target)
        self.reply_requests.append((key, messages))
        self.rendered_reply_requests.append(rendered)
        if self.fail_reply_request_at == len(self.reply_requests):
            self.reply_event.set()
            raise LineApiError("mock reply failure")
        self.replies.extend((key, message) for message in messages)
        self.reply_event.set()

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        rendered = self._render(user, messages)
        self.push_requests.append((user, messages))
        self.rendered_push_requests.append(rendered)
        if self.fail_all_push_requests or self.fail_push_request_at == len(
            self.push_requests
        ):
            self.push_event.set()
            raise LineApiError("mock push failure")
        self.pushes.extend((user, message) for message in messages)
        self.push_event.set()


class FakeTelegramClient:
    def __init__(self, configured: bool = True) -> None:
        self.configured = configured
        self.replies: list[tuple[str, Message]] = []
        self.pushes: list[tuple[str, Message]] = []
        self.reply_requests: list[tuple[str, tuple[Message, ...]]] = []
        self.push_requests: list[tuple[str, tuple[Message, ...]]] = []
        self.fail_reply_request_at: int | None = None
        self.fail_push_request_at: int | None = None
        self.fail_all_push_requests = False
        self.reply_event = asyncio.Event()
        self.push_event = asyncio.Event()
        self.callback_answers: list[str] = []
        self.callback_answer_requests: list[str] = []
        self.fail_callback_answer_at: int | None = None

    def compose(self, outcome: object) -> tuple[Message, ...]:
        return compose_telegram(outcome)  # type: ignore[arg-type]

    async def answer_callback_query(self, callback_query_id: str) -> None:
        self.callback_answer_requests.append(callback_query_id)
        if self.fail_callback_answer_at == len(self.callback_answer_requests):
            raise TelegramApiError("mock callback answer failure")
        self.callback_answers.append(callback_query_id)

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None:
        # Enforce the same limits as the real client so service-level tests
        # cannot "deliver" messages Telegram would reject.
        message_payloads(messages)
        key = target.key
        self.reply_requests.append((key, messages))
        if self.fail_reply_request_at == len(self.reply_requests):
            self.reply_event.set()
            raise TelegramApiError("mock reply failure")
        self.replies.extend((key, message) for message in messages)
        self.reply_event.set()

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        message_payloads(messages)
        self.push_requests.append((user, messages))
        if self.fail_all_push_requests or self.fail_push_request_at == len(
            self.push_requests
        ):
            self.push_event.set()
            raise TelegramApiError("mock push failure")
        self.pushes.extend((user, message) for message in messages)
        self.push_event.set()


def expected_line_quick_reply_items(
    settings_uri: str = "https://line.example.test/line/settings#token=test",
) -> list[dict[str, object]]:
    """The two quick reply buttons every LINE message must carry."""
    return [
        {
            "type": "action",
            "action": {
                "type": "message",
                "label": "立即查詢",
                "text": "/result",
            },
        },
        {
            "type": "action",
            "action": {
                "type": "uri",
                "label": "設定",
                "uri": settings_uri,
            },
        },
    ]


def render_line_message(
    message: Message,
    *,
    settings_uri: str = "https://line.example.test/line/settings#token=test",
) -> dict[str, object]:
    return _message_objects(
        (message,), settings_url_factory=lambda: settings_uri
    )[0]


def message_text_content(message: Message) -> str:
    """altText plus every text/label/uri string inside a rendered LINE payload.

    Renders the neutral message through the LINE adapter, then joins the
    visible strings so tests can assert on content with plain substring
    checks, regardless of layout details.
    """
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

    rendered = render_line_message(message)
    if rendered.get("type") == "text":
        parts.append(rendered["text"])
    else:
        parts.append(rendered["altText"])
        collect(rendered["contents"])
    return " ".join(parts)


async def launch_uvicorn(app: object) -> tuple[object, asyncio.Task, int]:
    """Start a real uvicorn server on an ephemeral loopback port.

    Returns ``(server, task, port)``. The caller owns shutdown: set
    ``server.should_exit`` and await ``task`` (uvicorn is imported lazily so
    files that never launch a server do not need it installed).
    """
    import uvicorn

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
