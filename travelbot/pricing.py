from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse

from .config import ExchangeRate, Monitor, Settings
from .constants import LINE_MAX_TEXT_CHARACTERS, MAX_OFFERS_PER_MESSAGE
from .models import (
    FlightOffer,
    FormattedOfferBatch,
    PricedOffer,
    SearchRequest,
)

RATE_MAX_AGE_DAYS = 30
NOTIFICATION_TOO_LONG_MESSAGE = "符合條件的票價資訊過長，無法完整顯示。"


def build_search_requests(
    settings: Settings,
    trip_days_override: int | None = None,
    today: date | None = None,
) -> tuple[SearchRequest, ...]:
    local_today = today or datetime.now(settings.timezone).date()
    requests: list[SearchRequest] = []
    for monitor in settings.monitors:
        if not monitor.enabled:
            continue
        destination = settings.destinations[monitor.destination]
        if monitor.date_start is not None and monitor.date_end is not None:
            start, end = monitor.date_start, monitor.date_end
        else:
            start = local_today + timedelta(days=1)
            end = start + timedelta(days=settings.search_window_days - 1)
        requests.append(
            SearchRequest(
                monitor_id=monitor.id,
                destination_id=destination.id,
                origins=settings.origin_airports,
                destinations=destination.airports,
                departure_start=start,
                departure_end=end,
                trip_days=trip_days_override or monitor.trip_days,
                adults=1,
                round_trip=True,
                nonstop=True,
            )
        )
    return tuple(requests)


def exchange_rate_is_current(
    rate: ExchangeRate, today: date, max_age_days: int = RATE_MAX_AGE_DAYS
) -> bool:
    age = (today - rate.as_of).days
    return 0 <= age <= max_age_days


def convert_to_twd(
    price: Decimal,
    currency: str,
    rates: dict[str, ExchangeRate],
    today: date,
) -> int | None:
    currency = currency.upper()
    if currency == "TWD":
        rate = Decimal("1")
    else:
        exchange_rate = rates.get(currency)
        if exchange_rate is None or not exchange_rate_is_current(exchange_rate, today):
            return None
        rate = exchange_rate.twd_per_unit
    converted = (price * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(converted)


def filter_offers(
    offers: tuple[FlightOffer, ...] | list[FlightOffer],
    request: SearchRequest,
    monitor: Monitor,
    settings: Settings,
    today: date | None = None,
) -> tuple[PricedOffer, ...]:
    local_today = today or datetime.now(settings.timezone).date()
    matched: list[PricedOffer] = []
    for offer in offers:
        if not _is_valid_offer(offer, request):
            continue
        price_twd = convert_to_twd(
            offer.total_price,
            offer.currency,
            settings.exchange_rates_to_twd,
            local_today,
        )
        if price_twd is None or price_twd > monitor.max_price_twd:
            continue
        matched.append(PricedOffer(offer=offer, total_price_twd=price_twd))
    return tuple(sorted(matched, key=lambda item: item.total_price_twd))


def _is_valid_offer(offer: FlightOffer, request: SearchRequest) -> bool:
    if offer.origin.upper() not in request.origins:
        return False
    if offer.destination.upper() not in request.destinations:
        return False
    if not request.departure_start <= offer.departure_date <= request.departure_end:
        return False
    if offer.return_date <= offer.departure_date:
        return False
    if (offer.return_date - offer.departure_date).days != request.trip_days:
        return False
    if request.adults != 1 or offer.adults != 1:
        return False
    if request.round_trip is not True or offer.return_date is None:
        return False
    if request.nonstop is not True or offer.direct is not True:
        return False
    if offer.taxes_included is not True:
        return False
    if not offer.airline.strip() or not offer.source.strip():
        return False
    if offer.total_price <= 0 or not offer.total_price.is_finite():
        return False
    if not offer.currency or len(offer.currency) != 3:
        return False
    if offer.queried_at.tzinfo is None or offer.queried_at.utcoffset() is None:
        return False
    if not offer.booking_url or not _is_https_url(offer.booking_url):
        return False
    if offer.link_provider not in {"airline", "aggregator"}:
        return False
    return True


def _is_https_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc)


def offer_identity(offer: FlightOffer) -> str:
    """Stable identity for the same carrier itinerary and travel dates."""
    numbers = ",".join(number.strip().casefold() for number in offer.flight_numbers)
    return "|".join(
        (
            offer.origin.upper(),
            offer.destination.upper(),
            offer.departure_date.isoformat(),
            offer.return_date.isoformat(),
            offer.airline.casefold().strip(),
            numbers,
        )
    )


def format_offers(offers: tuple[PricedOffer, ...] | list[PricedOffer]) -> str:
    if not offers:
        return "查無符合條件的機票"
    batch = build_offer_message(offers)
    return batch.text or NOTIFICATION_TOO_LONG_MESSAGE


def build_offer_message(
    offers: tuple[PricedOffer, ...] | list[PricedOffer],
) -> FormattedOfferBatch:
    """Build a bounded LINE message and return exactly which offers it contains."""
    if not offers:
        return FormattedOfferBatch("查無符合條件的機票", ())

    lines = ["✈️ 找到符合條件的機票："]
    delivered: list[PricedOffer] = []
    ordered = sorted(offers, key=lambda item: item.total_price_twd)
    for priced in ordered:
        if len(delivered) >= MAX_OFFERS_PER_MESSAGE:
            break
        block = _format_offer_block(len(delivered) + 1, priced)
        candidate = "\n".join((*lines, "", *block))
        if len(candidate) > LINE_MAX_TEXT_CHARACTERS:
            continue
        lines.extend(("", *block))
        delivered.append(priced)

    if not delivered:
        return FormattedOfferBatch("", ())

    omitted = len(offers) - len(delivered)
    if omitted > 0:
        suffix = f"\n另有 {omitted} 筆符合條件結果未列出。"
        candidate = "\n".join(lines) + suffix
        if len(candidate) <= LINE_MAX_TEXT_CHARACTERS:
            lines.append(suffix)
    return FormattedOfferBatch("\n".join(lines), tuple(delivered))


def _format_offer_block(index: int, priced: PricedOffer) -> tuple[str, ...]:
    offer = priced.offer
    original_price = f"{offer.total_price:,.2f} {offer.currency.upper()}"
    price = f"NT${priced.total_price_twd:,}"
    if offer.currency.upper() != "TWD":
        price += f"（約 {original_price}）"
    flights = ", ".join(offer.flight_numbers) or "航班資訊未提供"
    link_label = "航空公司官網" if offer.link_provider == "airline" else "彙整商"
    return (
        f"{index}. {offer.origin.upper()} ⇄ {offer.destination.upper()}｜{offer.airline}",
        f"去程 {offer.departure_date.isoformat()}　回程 {offer.return_date.isoformat()}",
        f"含稅總價 {price}｜航班 {flights}",
        f"來源：{offer.source}｜查詢：{offer.queried_at.isoformat()}",
        f"訂票連結（{link_label}）：{offer.booking_url}",
    )
