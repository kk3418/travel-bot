from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import parse_qs, urlparse

from .config import ExchangeRate, Monitor, Settings
from .constants import LINE_MAX_TEXT_UNITS, utf16_code_units
from .models import (
    DailyPriceItinerary,
    FormattedOfferBatch,
    OutboundMessage,
    PricedOffer,
    SearchRequest,
)

RATE_MAX_AGE_DAYS = 30
OVERSIZED_OFFER_WARNING = "{count} 筆每日價格因完整訊息／訂票連結超過 LINE 長度限制，已略過並留待下次搜尋。"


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
    offers: tuple[DailyPriceItinerary, ...] | list[DailyPriceItinerary],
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
        outbound_twd = convert_to_twd(
            offer.outbound_amount,
            offer.outbound_currency,
            settings.exchange_rates_to_twd,
            local_today,
        )
        inbound_twd = convert_to_twd(
            offer.inbound_amount,
            offer.inbound_currency,
            settings.exchange_rates_to_twd,
            local_today,
        )
        if outbound_twd is None or inbound_twd is None:
            continue
        reference_total = outbound_twd + inbound_twd
        if reference_total > monitor.max_price_twd:
            continue
        matched.append(
            PricedOffer(
                offer=offer,
                outbound_twd=outbound_twd,
                inbound_twd=inbound_twd,
                reference_total_twd=reference_total,
            )
        )
    return tuple(sorted(matched, key=lambda item: item.reference_total_twd))


def _is_valid_offer(offer: DailyPriceItinerary, request: SearchRequest) -> bool:
    if offer.origin.upper() not in request.origins:
        return False
    if offer.destination.upper() not in request.destinations:
        return False
    if not request.departure_start <= offer.departure_date <= request.departure_end:
        return False
    if offer.return_date != offer.departure_date + timedelta(days=request.trip_days):
        return False
    if request.adults != 1 or request.round_trip is not True or request.nonstop is not True:
        return False
    if not offer.airline.strip() or not offer.source.strip():
        return False
    for amount in (offer.outbound_amount, offer.inbound_amount):
        if not amount.is_finite() or amount <= 0:
            return False
    for currency in (offer.outbound_currency, offer.inbound_currency):
        if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
            return False
    if offer.queried_at.tzinfo is None or offer.queried_at.utcoffset() is None:
        return False
    return _is_valid_booking_url(offer)


def _is_valid_booking_url(offer: DailyPriceItinerary) -> bool:
    parsed = urlparse(offer.booking_url)
    if parsed.scheme != "https" or parsed.hostname != "booking.tigerairtw.com":
        return False
    query = parse_qs(parsed.query)
    expected = {
        "outbound": f"{offer.origin.upper()}-{offer.destination.upper()}",
        "departureDate": offer.departure_date.isoformat(),
        "inbound": f"{offer.destination.upper()}-{offer.origin.upper()}",
        "returnDate": offer.return_date.isoformat(),
        "adult": "1",
        "type": "roundTrip",
        "language": "zh-TW",
        "currencyCode": "TWD",
    }
    return all(query.get(key) == [value] for key, value in expected.items())


def offer_identity(offer: DailyPriceItinerary) -> str:
    """Identity for a route/date pair; price and timestamps are intentionally excluded."""
    return "|".join(
        (
            offer.origin.upper(),
            offer.destination.upper(),
            offer.departure_date.isoformat(),
            offer.return_date.isoformat(),
            offer.airline.casefold().strip(),
        )
    )


def build_offer_batch(
    offers: tuple[PricedOffer, ...] | list[PricedOffer],
) -> FormattedOfferBatch:
    """Create one complete LINE text message per daily-price itinerary."""
    messages: list[OutboundMessage] = []
    oversized: list[PricedOffer] = []
    for priced in sorted(offers, key=lambda item: item.reference_total_twd):
        text = _format_offer_message(priced)
        if utf16_code_units(text) > LINE_MAX_TEXT_UNITS:
            oversized.append(priced)
        else:
            messages.append(OutboundMessage(text=text, offer=priced))
    return FormattedOfferBatch(
        messages=tuple(messages),
        oversized_offers=tuple(oversized),
    )


def _format_amount(amount: Decimal, currency: str, twd: int) -> str:
    normalized = f"{amount:,.2f} {currency.upper()}"
    if currency.upper() == "TWD":
        return normalized
    return f"{normalized}（約 NT${twd:,}）"


def _format_offer_message(priced: PricedOffer) -> str:
    offer = priced.offer
    outbound = _format_amount(
        offer.outbound_amount, offer.outbound_currency, priced.outbound_twd
    )
    inbound = _format_amount(
        offer.inbound_amount, offer.inbound_currency, priced.inbound_twd
    )
    return "\n".join(
        (
            "✈️ 每日價格指標（已查證直飛航線）：",
            f"{offer.origin.upper()} ⇄ {offer.destination.upper()}｜{offer.airline}",
            f"去程 {offer.departure_date.isoformat()}｜{outbound}",
            f"回程 {offer.return_date.isoformat()}｜{inbound}",
            f"每日價格參考合計 NT${priced.reference_total_twd:,}",
            "每日價格指標，未確認含稅與可售總價",
            f"來源：{offer.source}｜查詢：{offer.queried_at.isoformat()}",
            f"訂票連結（航空公司官網）：{offer.booking_url}",
        )
    )
