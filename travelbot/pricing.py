from __future__ import annotations

from datetime import date

from .bot.compose import MAX_COMPOSED_OFFERS as MAX_RESULT_OFFERS
from .models import (
    DateSearchResult,
    FlightOffer,
    SearchOutcome,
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


def limit_outcome(outcome: SearchOutcome, limit: int) -> SearchOutcome:
    """Return an outcome capped to the cheapest ``limit`` offers.

    Non-mutating: cached outcomes stay complete for other users/entry points.
    """
    if len(outcome.offers) <= limit:
        return outcome
    return SearchOutcome(
        status=outcome.status,
        offers=outcome.offers[: max(0, limit)],
        failed_dates=outcome.failed_dates,
        error_message=outcome.error_message,
    )


def offer_sort_key(offer: FlightOffer) -> tuple[object, ...]:
    """Stable ordering: price, departure date, departure time, airline."""
    return (
        offer.total_price_twd,
        offer.departure_date,
        offer.departure_time,
        offer.airline,
    )
