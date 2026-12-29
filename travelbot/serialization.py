from __future__ import annotations

from .bot.texts import (
    GLOBAL_ERROR_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
)
from .models import FlightOffer, SearchOutcome

QUERY_NO_RESULTS_MESSAGE = "查無符合條件的機票。"
QUERY_STATUS_MESSAGES = {
    "quota_exhausted": QUOTA_EXHAUSTED_MESSAGE,
    "rate_limited": RATE_LIMITED_MESSAGE,
    "unconfigured": SOURCE_UNCONFIGURED_MESSAGE,
    "no_results": QUERY_NO_RESULTS_MESSAGE,
    "error": GLOBAL_ERROR_MESSAGE,
}


def serialize_offer(offer: FlightOffer) -> dict[str, object]:
    return {
        "origin": offer.origin,
        "destination": offer.destination,
        "departure_date": offer.departure_date.isoformat(),
        "return_date": offer.return_date.isoformat(),
        "airline": offer.airline,
        "airline_code": offer.airline_code,
        "airline_tag": offer.airline_tag,
        "departure_time": offer.departure_time.isoformat(),
        "arrival_time": offer.arrival_time.isoformat(),
        "duration_minutes": offer.duration_minutes,
        "return_departure_time": (
            offer.return_departure_time.isoformat()
            if offer.return_departure_time is not None
            else None
        ),
        "return_arrival_time": (
            offer.return_arrival_time.isoformat()
            if offer.return_arrival_time is not None
            else None
        ),
        "return_duration_minutes": offer.return_duration_minutes,
        "total_price_twd": offer.total_price_twd,
        "stops": offer.stops,
        "booking_url": offer.booking_url,
        "source": offer.source,
        "queried_at": offer.queried_at.isoformat(),
    }


def serialize_outcome(outcome: SearchOutcome) -> dict[str, object]:
    """One JSON body for every search outcome.

    Dates that appear neither in ``offers`` nor in ``failed_dates`` were
    searched successfully but had no qualifying flight.
    """
    payload: dict[str, object] = {
        "status": outcome.status,
        "offers": [serialize_offer(offer) for offer in outcome.offers],
        "failed_dates": [failed.isoformat() for failed in outcome.failed_dates],
    }
    message = QUERY_STATUS_MESSAGES.get(outcome.status)
    if message is not None:
        payload["message"] = message
    if outcome.error_message:
        payload["error_message"] = outcome.error_message
    return payload
