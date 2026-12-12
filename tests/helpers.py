from __future__ import annotations

import asyncio
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from travelbot.config import Destination, ExchangeRate, Monitor, Settings
from travelbot.line import LineApiError, _message_objects
from travelbot.models import DailyPriceItinerary, OutboundMessage, PricedOffer, RouteSearchResult
from travelbot.tigerair import build_booking_url


def make_settings(
    root: Path,
    *,
    monitors: tuple[Monitor, ...] | None = None,
    line_user_id: str = "U-push-user",
    allowed_user_id: str = "U-allowed",
) -> Settings:
    destinations = {
        destination.id: destination
        for destination in (
            Destination(id="tokyo", name="東京", region="日本", airports=("NRT", "HND")),
            Destination(id="osaka", name="大阪", region="日本", airports=("KIX",)),
            Destination(id="fukuoka", name="福岡", region="日本", airports=("FUK",)),
            Destination(id="okinawa", name="沖繩", region="日本", airports=("OKA",)),
        )
    }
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
        destinations=destinations,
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
    total_price: Decimal | None = None,
    outbound_amount: Decimal = Decimal("5000"),
    inbound_amount: Decimal = Decimal("5000"),
    currency: str = "TWD",
    outbound_currency: str | None = None,
    inbound_currency: str | None = None,
    airline: str = "台灣虎航",
    source: str = "Test daily prices",
    booking_url: str | None = None,
    queried_at: datetime | None = None,
) -> DailyPriceItinerary:
    if total_price is not None:
        outbound_amount = total_price / 2
        inbound_amount = total_price - outbound_amount
    return DailyPriceItinerary(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        outbound_amount=outbound_amount,
        outbound_currency=outbound_currency or currency,
        inbound_amount=inbound_amount,
        inbound_currency=inbound_currency or currency,
        airline=airline,
        source=source,
        queried_at=queried_at
        or datetime(2026, 12, 9, 1, 0, tzinfo=ZoneInfo("UTC")),
        booking_url=booking_url
        or build_booking_url(origin, destination, departure_date, return_date),
    )


def make_priced(
    offer: DailyPriceItinerary,
    *,
    outbound_twd: int | None = None,
    inbound_twd: int | None = None,
) -> PricedOffer:
    outbound = (
        int(offer.outbound_amount) if outbound_twd is None else outbound_twd
    )
    inbound = int(offer.inbound_amount) if inbound_twd is None else inbound_twd
    return PricedOffer(
        offer=offer,
        outbound_twd=outbound,
        inbound_twd=inbound,
        reference_total_twd=outbound + inbound,
    )


class FakeFlightProvider:
    def __init__(self, offers: tuple[DailyPriceItinerary, ...] = ()) -> None:
        self.offers = offers
        self.route_results: tuple[RouteSearchResult, ...] | None = None
        self.configured = True
        self.requests = []
        self.manual_flags: list[bool] = []

    async def search(self, requests, *, manual: bool, now):
        self.requests.extend(requests)
        self.manual_flags.append(manual)
        if self.route_results is not None:
            return self.route_results
        results = []
        for request in requests:
            for origin in request.origins:
                for destination in request.destinations:
                    offers = tuple(
                        offer
                        for offer in self.offers
                        if offer.origin == origin and offer.destination == destination
                    )
                    results.append(
                        RouteSearchResult(
                            monitor_id=request.monitor_id,
                            origin=origin,
                            destination=destination,
                            status="ok",
                            offers=offers,
                        )
                    )
        return tuple(results)


class FakeLineClient:
    def __init__(self, configured: bool = True) -> None:
        self.configured = configured
        self.replies: list[tuple[str, OutboundMessage]] = []
        self.pushes: list[tuple[str, OutboundMessage]] = []
        self.reply_requests: list[tuple[str, tuple[OutboundMessage, ...]]] = []
        self.push_requests: list[tuple[str, tuple[OutboundMessage, ...]]] = []
        self.fail_reply_request_at: int | None = None
        self.fail_push_request_at: int | None = None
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
        if self.fail_push_request_at == len(self.push_requests):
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
