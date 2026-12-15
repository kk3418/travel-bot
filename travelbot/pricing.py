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

OVERSIZED_OFFER_WARNING = (
    "{count} 筆機票因訂票連結超過 LINE 長度限制，已略過。"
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


def _format_time(value: object) -> str:
    return value.strftime("%H:%M")  # type: ignore[union-attr]


def _format_duration(minutes: int) -> str:
    hours, remainder = divmod(minutes, 60)
    if hours and remainder:
        return f"{hours} 小時 {remainder} 分"
    if hours:
        return f"{hours} 小時"
    return f"{remainder} 分"


def _offer_detail_lines(offer: FlightOffer) -> tuple[str, ...]:
    return (
        f"{offer.origin} ⇄ {offer.destination}｜{offer.airline}",
        (
            f"去程 {offer.departure_date.isoformat()}｜"
            f"{_format_time(offer.departure_time)}–{_format_time(offer.arrival_time)}"
            f"（{_format_duration(offer.duration_minutes)}）"
        ),
        f"回程 {offer.return_date.isoformat()}",
        f"來回總價 NT${offer.total_price_twd:,}",
        "來回總價含稅／費，回程航班明細以 Google Flights 為準",
        f"來源：{offer.source}｜查詢：{offer.queried_at.isoformat()}",
    )


def format_offer_text(offer: FlightOffer) -> str:
    """Legacy text layout, kept as the parity reference for tests."""
    return "\n".join(
        (
            "✈️ 低價機票提醒：",
            *_offer_detail_lines(offer),
            f"查看 Google Flights：{offer.booking_url}",
        )
    )


def _bubble_text(text: str, **options: object) -> dict[str, object]:
    return {"type": "text", "text": text, "wrap": True, **options}


def build_offer_bubble(offer: FlightOffer) -> dict[str, object]:
    """One Flex bubble per offer, carrying every text-layout field."""
    (
        route_airline,
        outbound_line,
        return_line,
        total_line,
        disclaimer,
        source_line,
    ) = _offer_detail_lines(offer)
    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                _bubble_text("✈️ 低價機票提醒", weight="bold", size="lg"),
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                _bubble_text(route_airline, weight="bold"),
                _bubble_text(outbound_line),
                _bubble_text(return_line),
                _bubble_text(total_line, weight="bold"),
                _bubble_text(disclaimer, size="xs", color="#999999"),
                _bubble_text(source_line, size="xs", color="#999999"),
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "action": {
                        "type": "uri",
                        "label": "查看 Google Flights",
                        "uri": offer.booking_url,
                    },
                }
            ],
        },
    }


def build_status_bubble(text: str) -> dict[str, object]:
    """Non-ticket trailing bubble for partial-date failures."""
    return {
        "type": "bubble",
        "body": {
            "type": "box",
            "layout": "vertical",
            "contents": [_bubble_text(text, size="xs", color="#999999")],
        },
    }


def build_offer_carousel(
    bubbles: tuple[dict[str, object], ...],
) -> dict[str, object]:
    return {"type": "carousel", "contents": list(bubbles)}


def carousel_alt_text(offers: tuple[FlightOffer, ...]) -> str:
    """Notification-list text for a carousel; LINE allows 1,500 chars."""
    if not offers:
        raise ValueError("A carousel needs at least one offer.")
    first = offers[0]
    lowest = min(offer.total_price_twd for offer in offers)
    return (
        f"{first.origin} ⇄ {first.destination} 低價機票提醒："
        f"{len(offers)} 天，最低 NT${lowest:,}"
    )
