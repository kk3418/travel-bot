from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal

from .sources import DEFAULT_SOURCE, Source


@dataclass(frozen=True)
class SearchCriteria:
    """Resolved search conditions shared by LINE, Telegram, push and HTTP API."""

    origin: str
    destination: str
    date_start: date
    date_end: date
    # Empty tuple means no airline restriction (search all airlines);
    # a non-empty sorted tuple restricts results to those airlines.
    airlines: tuple[str, ...] = ()
    # Maximum transfers per direction: None = unrestricted, 0 = direct,
    # 1 = at most one stop, 2 = at most two stops.
    max_stops: int | None = None
    # Canonical source id ("skyscanner" by default); resolved, never None.
    source: Source = DEFAULT_SOURCE

    def as_key(self) -> tuple[object, ...]:
        return (
            self.origin,
            self.destination,
            self.date_start,
            self.date_end,
            self.airlines,
            self.max_stops,
            self.source,
        )


@dataclass(frozen=True)
class UserNotifySettings:
    """Per-user daily push opt-in setting; default is disabled."""

    enabled: bool = False
    daily_time: str | None = None
    start_date: date | None = None
    # Number of cheapest offers returned by all personal queries (daily push,
    # /result and web query); 5 is the default for new users and legacy rows.
    # Stored in user_push_settings for compatibility.
    result_limit: int = 5


@dataclass(frozen=True)
class UserSearchSettings:
    """Per-user nullable overrides; None falls back to config/defaults."""

    destination: str | None = None
    date_start: date | None = None
    date_end: date | None = None
    airlines: tuple[str, ...] | None = None
    max_stops: int | None = None
    # None means no per-user override (resolves to the default Skyscanner source).
    source: Source | None = None


@dataclass(frozen=True)
class FlightOffer:
    """One bookable round-trip fare from a configured flight source.

    Source payloads expose the outbound segments and the total round-trip
    price; `return_date` is derived from the query. Sources that also expose
    return-leg details populate the optional return time/duration fields;
    sources without them keep them None.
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
    stops: int = 0
    # Full shared-flight tag ("承攬：…") or "" when no segment is shared.
    airline_tag: str = ""
    # Optional return-leg details; None when the source does not expose them.
    return_departure_time: time | None = None
    return_arrival_time: time | None = None
    return_duration_minutes: int | None = None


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
