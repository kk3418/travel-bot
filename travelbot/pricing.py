from __future__ import annotations

from datetime import date

from .config import Settings
from .criteria import validate_criteria
from .models import (
    DateSearchResult,
    FlightOffer,
    SearchCriteria,
    SearchOutcome,
    SearchPlan,
)

MAX_RESULT_OFFERS = 20


def build_search_plan(
    settings: Settings,
    criteria: SearchCriteria,
    *,
    today: date | None = None,
) -> SearchPlan:
    """Build the single round-trip plan for one departure/return date pair."""
    validate_criteria(criteria, today=today)
    return SearchPlan(
        origin=criteria.origin,
        destination=criteria.destination,
        date_start=criteria.date_start,
        date_end=criteria.date_end,
        airlines=criteria.airlines,
    )


def select_outcome(
    results: tuple[DateSearchResult, ...],
    *,
    max_offers: int = MAX_RESULT_OFFERS,
) -> SearchOutcome:
    """Collect all qualifying offers, sort by price and keep the cheapest."""
    offers: list[FlightOffer] = []
    failed_dates: list[date] = []
    for result in results:
        if result.status == "error":
            failed_dates.append(result.departure_date)
            continue
        if result.status != "ok" or not result.offers:
            continue
        offers.extend(result.offers)

    selected = tuple(
        sorted(offers, key=offer_sort_key)[: max(0, max_offers)]
    )
    if selected:
        status = "results"
    elif failed_dates:
        status = "error"
    else:
        status = "no_results"
    return SearchOutcome(
        status=status,
        offers=selected,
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
