from __future__ import annotations

import asyncio
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.config import Destination, ExchangeRate, Monitor, Settings
from travelbot.line import LineApiError
from travelbot.models import FlightOffer


def make_settings(
    root: Path,
    *,
    monitors: tuple[Monitor, ...] | None = None,
    line_user_id: str = "U-push-user",
    allowed_user_id: str = "U-allowed",
) -> Settings:
    destination = Destination(
        id="tokyo", name="東京", region="日本", airports=("NRT", "HND")
    )
    monitor_list = monitors or (
        Monitor(
            id="tokyo-5-days",
            enabled=True,
            destination="tokyo",
            max_price_twd=12000,
            trip_days=5,
            date_start=None,
            date_end=None,
        ),
    )
    return Settings(
        root=root,
        timezone=ZoneInfo("Asia/Taipei"),
        daily_at=time(9, 0),
        search_window_days=90,
        default_trip_days=5,
        origin_airports=("TPE", "TSA"),
        destinations={"tokyo": destination},
        monitors=monitor_list,
        exchange_rates_to_twd={
            "TWD": ExchangeRate(Decimal("1"), date(2026, 12, 9)),
            "JPY": ExchangeRate(Decimal("0.22"), date(2026, 12, 9)),
        },
        state_path=root / "state.sqlite3",
        line_channel_secret="test-channel-secret",
        line_channel_access_token="test-token",
        line_user_id=line_user_id,
        line_allowed_user_id=allowed_user_id,
    )


def make_offer(
    *,
    origin: str = "TPE",
    destination: str = "NRT",
    departure_date: date = date(2027, 1, 10),
    return_date: date = date(2027, 1, 15),
    total_price: Decimal = Decimal("12000"),
    currency: str = "TWD",
    taxes_included: bool = True,
    direct: bool = True,
    adults: int = 1,
    airline: str = "Example Air",
    flight_numbers: tuple[str, ...] = ("EA101", "EA102"),
    source: str = "Test provider",
    booking_url: str = "https://airline.example/book",
    link_provider: str = "airline",
) -> FlightOffer:
    return FlightOffer(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        total_price=total_price,
        currency=currency,
        taxes_included=taxes_included,
        direct=direct,
        adults=adults,
        airline=airline,
        flight_numbers=flight_numbers,
        source=source,
        queried_at=datetime(2026, 12, 9, 1, 0, tzinfo=ZoneInfo("UTC")),
        booking_url=booking_url,
        link_provider=link_provider,  # type: ignore[arg-type]
    )


class FakeFlightProvider:
    def __init__(self, offers: tuple[FlightOffer, ...] = ()) -> None:
        self.offers = offers
        self.configured = True
        self.requests = []

    async def search(self, request):
        self.requests.append(request)
        return self.offers


class FakeLineClient:
    def __init__(self, configured: bool = True) -> None:
        self.configured = configured
        self.replies: list[tuple[str, str]] = []
        self.pushes: list[tuple[str, str]] = []
        self.reply_requests: list[tuple[str, tuple[str, ...]]] = []
        self.push_requests: list[tuple[str, tuple[str, ...]]] = []
        self.fail_reply_request_at: int | None = None
        self.fail_push_request_at: int | None = None
        self.reply_event = asyncio.Event()
        self.push_event = asyncio.Event()

    async def reply(self, reply_token: str, text: str) -> None:
        await self.reply_messages(reply_token, (text,))

    async def reply_messages(self, reply_token: str, texts: tuple[str, ...]) -> None:
        self.reply_requests.append((reply_token, texts))
        if self.fail_reply_request_at == len(self.reply_requests):
            self.reply_event.set()
            raise LineApiError("mock reply failure")
        self.replies.extend((reply_token, text) for text in texts)
        self.reply_event.set()

    async def push(self, recipient_id: str, text: str) -> None:
        await self.push_messages(recipient_id, (text,))

    async def push_messages(self, recipient_id: str, texts: tuple[str, ...]) -> None:
        self.push_requests.append((recipient_id, texts))
        if self.fail_push_request_at == len(self.push_requests):
            self.push_event.set()
            raise LineApiError("mock push failure")
        self.pushes.extend((recipient_id, text) for text in texts)
        self.push_event.set()
