from __future__ import annotations

import asyncio
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.bot.base import LINE_CHANNEL, Recipient, ReplyTarget, TransportRouter
from travelbot.bot.line import LineApiError, _message_objects, compose_carousel
from travelbot.bot.message import CarouselMessage, Message, StatusMessage
from travelbot.bot.telegram import TelegramApiError, compose_telegram, message_payloads
from travelbot.config import RateLimitSettings, Settings
from travelbot.store import NotificationStore
from travelbot.models import (
    DateSearchResult,
    FlightOffer,
    SearchCriteria,
    SearchPlan,
)


def make_settings(
    root: Path,
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    airlines: tuple[str, ...] = ("CI", "BR", "JL", "CX", "JX", "IT"),
    daily_search_limit: int = 10,
    telegram_bot_token: str = "",
    query_token: str = "",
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
        airlines=airlines,
        daily_search_limit=daily_search_limit,
        state_path=root / "state.sqlite3",
        line_channel_secret="test-channel-secret",
        line_channel_access_token="test-token",
        telegram_bot_token=telegram_bot_token,
        query_token=query_token,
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


def line_router(line: "FakeLineClient") -> TransportRouter:
    """Wrap a single LINE transport in a router (the common test setup)."""
    return TransportRouter({LINE_CHANNEL: line})


def make_criteria(
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    date_start: date = date(2027, 2, 8),
    date_end: date = date(2027, 2, 13),
    airlines: tuple[str, ...] = ("BR", "CI", "CX", "IT", "JL", "JX"),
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
    source: str = "Google Flights（fast-flights）",
    queried_at: datetime | None = None,
) -> FlightOffer:
    return FlightOffer(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        airline=airline,
        airline_code=airline_code,
        departure_time=departure_time,
        arrival_time=arrival_time,
        duration_minutes=duration_minutes,
        total_price_twd=total_price_twd,
        booking_url=booking_url,
        source=source,
        queried_at=queried_at
        or datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei")),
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
    ) -> None:
        self.results = results
        self.configured = configured
        self.error = error
        self.plans: list[SearchPlan] = []
        self.nows: list[datetime] = []

    async def search(
        self, plan: SearchPlan, *, now: datetime
    ) -> tuple[DateSearchResult, ...]:
        self.plans.append(plan)
        self.nows.append(now)
        if self.error is not None:
            raise self.error
        if self.results is not None:
            return self.results
        return tuple(
            make_date_result(departure_date)
            for departure_date in plan.departure_dates
        )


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

    def compose(self, outcome: object) -> tuple[Message, ...]:
        return compose_carousel(outcome)  # type: ignore[arg-type]

    def _target_key(self, target: ReplyTarget) -> str:
        return target.key

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None:
        # Enforce the same limits as the real client (message count, text
        # length, altText, flex JSON size) so service-level tests cannot
        # "deliver" messages LINE would reject.
        _message_objects(messages)
        key = self._target_key(target)
        self.reply_requests.append((key, messages))
        if self.fail_reply_request_at == len(self.reply_requests):
            self.reply_event.set()
            raise LineApiError("mock reply failure")
        self.replies.extend((key, message) for message in messages)
        self.reply_event.set()

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        _message_objects(messages)
        self.push_requests.append((user, messages))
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
        self.markup_edits: list[tuple[str, int, dict[str, object]]] = []
        self.fail_callback_answer_at: int | None = None
        self.fail_markup_edit_at: int | None = None

    def compose(self, outcome: object) -> tuple[Message, ...]:
        return compose_telegram(outcome)  # type: ignore[arg-type]

    async def answer_callback_query(self, callback_query_id: str) -> None:
        self.callback_answer_requests.append(callback_query_id)
        if self.fail_callback_answer_at == len(self.callback_answer_requests):
            raise TelegramApiError("mock callback answer failure")
        self.callback_answers.append(callback_query_id)

    async def edit_message_reply_markup(
        self,
        chat_id: str,
        message_id: int,
        reply_markup: dict[str, object],
    ) -> None:
        self.markup_edits.append((chat_id, message_id, reply_markup))
        if self.fail_markup_edit_at == len(self.markup_edits):
            raise TelegramApiError("mock markup edit failure")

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


def expected_line_command_quick_reply_items() -> list[dict[str, object]]:
    """The seven command quick reply buttons every LINE message must carry."""
    return [
        {
            "type": "action",
            "action": {
                "type": "message",
                "label": label,
                "text": text,
            },
        }
        for label, text in (
            ("指令說明", "/help"),
            ("立即查詢", "/query"),
            ("日期", "/dates"),
            ("目的地", "/destination"),
            ("航空", "/airlines"),
            ("推播", "/notify"),
            ("重設", "/reset"),
        )
    ]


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

    rendered = _message_objects((message,))[0]
    if rendered.get("type") == "text":
        parts.append(rendered["text"])
    else:
        parts.append(rendered["altText"])
        collect(rendered["contents"])
    return " ".join(parts)
