from __future__ import annotations

import asyncio
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.config import Settings
from travelbot.line import LineApiError, _message_objects
from travelbot.models import (
    DateSearchResult,
    FlightOffer,
    OutboundMessage,
    SearchCriteria,
    SearchPlan,
)


def make_settings(
    root: Path,
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    trip_days: int = 6,
    airlines: tuple[str, ...] = ("CI", "BR", "JL", "CX", "JX", "IT"),
    daily_search_limit: int = 10,
    line_allowed_user_ids: tuple[str, ...] = ("U-allowed",),
    query_token: str = "",
) -> Settings:
    return Settings(
        root=root,
        timezone=ZoneInfo("Asia/Taipei"),
        daily_at=time(9, 0),
        origin=origin,
        destination=destination,
        trip_days=trip_days,
        airlines=airlines,
        daily_search_limit=daily_search_limit,
        state_path=root / "state.sqlite3",
        line_channel_secret="test-channel-secret",
        line_channel_access_token="test-token",
        line_allowed_user_ids=line_allowed_user_ids,
        query_token=query_token,
    )


def make_criteria(
    *,
    origin: str = "TPE",
    destination: str = "FUK",
    date_start: date = date(2027, 2, 8),
    date_end: date = date(2027, 2, 21),
    trip_days: int = 6,
) -> SearchCriteria:
    return SearchCriteria(
        origin=origin,
        destination=destination,
        date_start=date_start,
        date_end=date_end,
        trip_days=trip_days,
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
        self.replies: list[tuple[str, OutboundMessage]] = []
        self.pushes: list[tuple[str, OutboundMessage]] = []
        self.reply_requests: list[tuple[str, tuple[OutboundMessage, ...]]] = []
        self.push_requests: list[tuple[str, tuple[OutboundMessage, ...]]] = []
        self.fail_reply_request_at: int | None = None
        self.fail_push_request_at: int | None = None
        self.fail_all_push_requests = False
        self.reply_event = asyncio.Event()
        self.push_event = asyncio.Event()

    async def reply(self, reply_token: str, text: str) -> None:
        await self.reply_messages(reply_token, (OutboundMessage(text),))

    async def reply_messages(
        self, reply_token: str, messages: tuple[OutboundMessage, ...]
    ) -> None:
        # Enforce the same limits as the real client (message count, text
        # length, altText, flex JSON size) so service-level tests cannot
        # "deliver" messages LINE would reject.
        _message_objects(messages)
        self.reply_requests.append((reply_token, messages))
        if self.fail_reply_request_at == len(self.reply_requests):
            self.reply_event.set()
            raise LineApiError("mock reply failure")
        self.replies.extend((reply_token, message) for message in messages)
        self.reply_event.set()

    async def push(self, recipient_id: str, text: str) -> None:
        await self.push_messages(recipient_id, (OutboundMessage(text),))

    async def push_messages(
        self, recipient_id: str, messages: tuple[OutboundMessage, ...]
    ) -> None:
        _message_objects(messages)
        self.push_requests.append((recipient_id, messages))
        if self.fail_all_push_requests or self.fail_push_request_at == len(
            self.push_requests
        ):
            self.push_event.set()
            raise LineApiError("mock push failure")
        self.pushes.extend((recipient_id, message) for message in messages)
        self.push_event.set()


def message_text_content(message: OutboundMessage) -> str:
    """altText plus every text/label/uri string inside a flex payload.

    Joins them into one string so tests can assert on visible content with
    plain substring checks, regardless of layout details.
    """
    parts: list[str] = [message.text]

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

    if message.flex is not None:
        collect(message.flex)
    return " ".join(parts)
