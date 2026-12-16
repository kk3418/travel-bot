from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal


@dataclass(frozen=True)
class SearchCriteria:
    """Resolved search conditions shared by LINE and the HTTP API."""

    origin: str
    destination: str
    date_start: date
    date_end: date
    trip_days: int

    @property
    def search_days(self) -> int:
        return (self.date_end - self.date_start).days + 1

    def as_key(self) -> tuple[str, str, date, date, int]:
        return (
            self.origin,
            self.destination,
            self.date_start,
            self.date_end,
            self.trip_days,
        )


@dataclass(frozen=True)
class UserSearchSettings:
    """Per-user nullable overrides; None falls back to config/defaults."""

    destination: str | None = None
    trip_days: int | None = None
    date_start: date | None = None
    date_end: date | None = None


@dataclass(frozen=True)
class SearchPlan:
    """The single route and departure dates to search."""

    origin: str
    destination: str
    departure_dates: tuple[date, ...]
    trip_days: int
    airlines: tuple[str, ...]

    def return_date(self, departure_date: date) -> date:
        return departure_date + timedelta(days=self.trip_days - 1)


@dataclass(frozen=True)
class FlightOffer:
    """One bookable round-trip fare visible in Google Flights.

    fast-flights only exposes the outbound segment and the total round-trip
    price; `return_date` is derived from the query, not from the payload.
    """

    origin: str
    destination: str
    departure_date: date
    return_date: date
    airline: str
    airline_code: str
    departure_time: time
    arrival_time: time
    duration_minutes: int
    total_price_twd: int
    booking_url: str
    source: str
    queried_at: datetime


@dataclass(frozen=True)
class DateSearchResult:
    departure_date: date
    return_date: date
    status: Literal["ok", "no_results", "error"]
    offers: tuple[FlightOffer, ...] = ()
    error_message: str | None = None


@dataclass(frozen=True)
class SearchOutcome:
    status: Literal[
        "unconfigured",
        "quota_exhausted",
        "error",
        "no_results",
        "results",
    ]
    offers: tuple[FlightOffer, ...] = ()
    failed_dates: tuple[date, ...] = ()
    error_message: str | None = None


@dataclass(frozen=True)
class OutboundMessage:
    """One LINE message: plain text, or a Flex carousel via `flex`.

    `text` doubles as the Flex altText (notification-list preview) when
    `flex` is set. `offers` carries every ticket page in the carousel;
    `offer` keeps the cheapest page for ordering and counting.
    """

    text: str
    offer: FlightOffer | None = None
    flex: dict[str, object] | None = None
    offers: tuple[FlightOffer, ...] = ()
