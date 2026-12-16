from __future__ import annotations

from datetime import date, timedelta

from .config import Settings
from .criteria import validate_criteria
from .models import (
    DateSearchResult,
    FlightOffer,
    SearchCriteria,
    SearchOutcome,
    SearchPlan,
)


def build_search_plan(
    settings: Settings,
    criteria: SearchCriteria,
    *,
    today: date | None = None,
) -> SearchPlan:
    """Build the single-route plan with both legs inside the travel window.

    Only departure dates whose return (`departure + trip_days - 1`) is still
    within `criteria.date_end` are searched; dates before today are skipped.
    """
    validate_criteria(criteria)
    local_today = today or date.today()
    last_departure = criteria.date_end - timedelta(days=criteria.trip_days - 1)
    start = max(criteria.date_start, local_today)
    if start > last_departure:
        departure_dates: tuple[date, ...] = ()
    else:
        count = (last_departure - start).days + 1
        departure_dates = tuple(
            start + timedelta(days=offset) for offset in range(count)
        )
    return SearchPlan(
        origin=criteria.origin,
        destination=criteria.destination,
        departure_dates=departure_dates,
        trip_days=criteria.trip_days,
        airlines=settings.airlines,
    )


def select_outcome(
    results: tuple[DateSearchResult, ...],
    *,
    max_offers: int = 8,
) -> SearchOutcome:
    """Pick the cheapest offer per departure date, then the cheapest dates."""
    daily_best: dict[date, FlightOffer] = {}
    failed_dates: list[date] = []
    for result in results:
        if result.status == "error":
            failed_dates.append(result.departure_date)
            continue
        if result.status != "ok" or not result.offers:
            continue
        cheapest = min(result.offers, key=offer_sort_key)
        daily_best[result.departure_date] = cheapest

    offers = tuple(
        sorted(daily_best.values(), key=offer_sort_key)[: max(0, max_offers)]
    )
    if offers:
        status = "results"
    elif failed_dates:
        status = "error"
    else:
        status = "no_results"
    return SearchOutcome(
        status=status,
        offers=offers,
        failed_dates=tuple(sorted(failed_dates)),
    )


def offer_sort_key(offer: FlightOffer) -> tuple[object, ...]:
    """Stable ordering: price, departure date, departure time, airline."""
    return (
        offer.total_price_twd,
        offer.departure_date,
        offer.departure_time,
        offer.airline,
    )
