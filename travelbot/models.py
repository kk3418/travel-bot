from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal


@dataclass(frozen=True)
class SearchCriteria:
    """Resolved search conditions shared by LINE, Telegram, push and HTTP API."""

    origin: str
    destination: str
    date_start: date
    date_end: date
    airlines: tuple[str, ...]

    @property
    def search_days(self) -> int:
        return (self.date_end - self.date_start).days + 1

    def as_key(self) -> tuple[object, ...]:
        return (
            self.origin,
            self.destination,
            self.date_start,
            self.date_end,
            self.airlines,
        )


@dataclass(frozen=True)
class UserNotifySettings:
    """Per-user daily push opt-in setting; default is disabled."""

    enabled: bool = False
    daily_time: str | None = None
    start_date: date | None = None


@dataclass(frozen=True)
class UserSearchSettings:
    """Per-user nullable overrides; None falls back to config/defaults."""

    destination: str | None = None
    date_start: date | None = None
    date_end: date | None = None
    airlines: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SearchPlan:
    """The single route and one round-trip date pair to search."""

    origin: str
    destination: str
    date_start: date
    date_end: date
    airlines: tuple[str, ...]

    @property
    def departure_dates(self) -> tuple[date, ...]:
        return (self.date_start,)

    def return_date(self, departure_date: date) -> date:
        if departure_date != self.date_start:
            raise ValueError("SearchPlan only contains the single date_start.")
        return self.date_end


@dataclass(frozen=True)
class FlightOffer:
    """One bookable round-trip fare visible in Google Flights.

    fast-flights only exposes the outbound segments and the total round-trip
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
        "rate_limited",
        "error",
        "no_results",
        "results",
    ]
    offers: tuple[FlightOffer, ...] = ()
    failed_dates: tuple[date, ...] = ()
    error_message: str | None = None
