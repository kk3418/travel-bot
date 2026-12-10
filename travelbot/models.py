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
class FlightOffer:
    origin: str
    destination: str
    departure_date: date
    return_date: date
    total_price: Decimal
    currency: str
    taxes_included: bool
    direct: bool
    adults: int
    airline: str
    flight_numbers: tuple[str, ...]
    source: str
    queried_at: datetime
    booking_url: str
    link_provider: Literal["airline", "aggregator"]


@dataclass(frozen=True)
class PricedOffer:
    offer: FlightOffer
    total_price_twd: int


@dataclass(frozen=True)
class OutboundMessage:
    text: str
    offer: PricedOffer | None = None


@dataclass(frozen=True)
class FormattedOfferBatch:
    messages: tuple[OutboundMessage, ...]
    oversized_offers: tuple[PricedOffer, ...] = ()


@dataclass(frozen=True)
class SearchOutcome:
    status: Literal["unconfigured", "error", "no_results", "results"]
    offers: tuple[PricedOffer, ...] = ()
    error_message: str | None = None
