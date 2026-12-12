from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class SearchRequest:
    monitor_id: str
    destination_id: str
    origins: tuple[str, ...]
    destinations: tuple[str, ...]
    departure_start: date
    departure_end: date
    trip_days: int
    adults: int = 1
    round_trip: bool = True
    nonstop: bool = True


@dataclass(frozen=True)
class DailyPricePoint:
    date: date
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class DailyPriceBatch:
    origin: str
    destination: str
    prices: dict[date, DailyPricePoint]
    source: str
    queried_at: datetime


@dataclass(frozen=True)
class DailyPriceItinerary:
    origin: str
    destination: str
    departure_date: date
    return_date: date
    outbound_amount: Decimal
    outbound_currency: str
    inbound_amount: Decimal
    inbound_currency: str
    airline: str
    source: str
    queried_at: datetime
    booking_url: str


@dataclass(frozen=True)
class PricedOffer:
    offer: DailyPriceItinerary
    outbound_twd: int
    inbound_twd: int
    reference_total_twd: int

    @property
    def total_price_twd(self) -> int:
        return self.reference_total_twd


@dataclass(frozen=True)
class RouteSearchResult:
    monitor_id: str
    origin: str
    destination: str
    status: Literal["ok", "error", "unsupported", "quota_exhausted"]
    offers: tuple[DailyPriceItinerary, ...] = ()
    error_message: str | None = None


@dataclass(frozen=True)
class OutboundMessage:
    """One LINE message: plain text, or a Flex carousel via `flex`.

    `text` doubles as the Flex altText (notification-list preview) when
    `flex` is set. `offers` carries every ticket page in the carousel so the
    delivery path can record all of them for dedup; `offer` keeps the
    cheapest page for ordering and counting.
    """

    text: str
    offer: PricedOffer | None = None
    flex: dict[str, object] | None = None
    offers: tuple[PricedOffer, ...] = ()


@dataclass(frozen=True)
class SearchOutcome:
    status: Literal["unconfigured", "error", "no_results", "results"]
    offers: tuple[PricedOffer, ...] = ()
    route_results: tuple[RouteSearchResult, ...] = ()
    error_message: str | None = None
