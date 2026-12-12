from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import parse_qs, urlparse

from .config import ExchangeRate, Monitor, Settings
from .models import (
    DailyPriceItinerary,
    PricedOffer,
    SearchRequest,
)

RATE_MAX_AGE_DAYS = 30
OVERSIZED_OFFER_WARNING = "{count} 筆每日價格因訂票連結超過 LINE 長度限制，已略過並留待下次搜尋。"
JAPAN_REGION = "日本"
AUTO_MONITOR_PREFIX = "auto-"
# Kept only so synthesized monitors satisfy the Monitor shape; offer filtering
# no longer applies a budget cap (results are per-location lowest price only).
FALLBACK_MAX_PRICE_TWD = 12000


def effective_monitors(settings: Settings) -> tuple[Monitor, ...]:
    """Monitors covering every Tigerair-searchable (Japan) destination.

    Every enabled monitor of a Japan destination is kept with its own
    trip_days and date range (the provider unions their date ranges and
    pairs each trip length separately). A Japan destination without any
    enabled monitor gets a synthesized fallback monitor (default_trip_days,
    rolling 90-day window), so widening the search scope never depends on
    which monitors happen to be enabled. Monitors of non-Japan destinations
    are excluded: Tigerair offers no searchable routes for them.
    """
    enabled_by_destination: dict[str, list[Monitor]] = {}
    for monitor in settings.monitors:
        if monitor.enabled:
            enabled_by_destination.setdefault(monitor.destination, []).append(monitor)
    effective: list[Monitor] = []
    for destination in settings.destinations.values():
        if destination.region != JAPAN_REGION:
            continue
        monitors = enabled_by_destination.get(destination.id)
        if monitors:
            effective.extend(monitors)
            continue
        effective.append(
            Monitor(
                id=f"{AUTO_MONITOR_PREFIX}{destination.id}",
                enabled=True,
                destination=destination.id,
                max_price_twd=FALLBACK_MAX_PRICE_TWD,
                trip_days=settings.default_trip_days,
                date_start=None,
                date_end=None,
            )
        )
    return tuple(effective)


def build_search_requests(
    settings: Settings,
    trip_days_override: int | None = None,
    today: date | None = None,
) -> tuple[SearchRequest, ...]:
    local_today = today or datetime.now(settings.timezone).date()
    requests: list[SearchRequest] = []
    for monitor in effective_monitors(settings):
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


def _format_amount(amount: Decimal, currency: str, twd: int) -> str:
    normalized = f"{amount:,.2f} {currency.upper()}"
    if currency.upper() == "TWD":
        return normalized
    return f"{normalized}（約 NT${twd:,}）"


def _offer_detail_lines(priced: PricedOffer) -> tuple[str, ...]:
    """Shared offer fields: route/airline, per-direction amounts, reference
    total, disclaimer, and source timestamp. The Flex bubble is built from
    these lines in production; `format_offer_text` renders the same lines as
    the legacy text layout that tests use as the parity reference."""
    offer = priced.offer
    outbound = _format_amount(
        offer.outbound_amount, offer.outbound_currency, priced.outbound_twd
    )
    inbound = _format_amount(
        offer.inbound_amount, offer.inbound_currency, priced.inbound_twd
    )
    return (
        f"{offer.origin.upper()} ⇄ {offer.destination.upper()}｜{offer.airline}",
        f"去程 {offer.departure_date.isoformat()}｜{outbound}",
        f"回程 {offer.return_date.isoformat()}｜{inbound}",
        f"每日價格參考合計 NT${priced.reference_total_twd:,}",
        "每日價格指標，未確認含稅與可售總價",
        f"來源：{offer.source}｜查詢：{offer.queried_at.isoformat()}",
    )


def format_offer_text(priced: PricedOffer) -> str:
    """Legacy text layout, kept as the parity reference for tests.

    Production messages are Flex bubbles built from the same detail lines;
    nothing on the send path renders this layout anymore.
    """
    return "\n".join(
        (
            "✈️ 每日價格指標（已查證直飛航線）：",
            *_offer_detail_lines(priced),
            f"訂票連結（航空公司官網）：{priced.offer.booking_url}",
        )
    )


def _bubble_text(text: str, **options: object) -> dict[str, object]:
    return {"type": "text", "text": text, "wrap": True, **options}


def build_offer_bubble(priced: PricedOffer) -> dict[str, object]:
    """One Flex bubble per offer, carrying every text-layout field; the booking
    link becomes a footer button instead of a text line."""
    (
        route_airline,
        outbound_line,
        inbound_line,
        total_line,
        disclaimer,
        source_line,
    ) = _offer_detail_lines(priced)
    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                _bubble_text("✈️ 每日價格指標", weight="bold", size="lg"),
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                _bubble_text(route_airline, weight="bold"),
                _bubble_text(outbound_line),
                _bubble_text(inbound_line),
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
                        "label": "前往官網訂票",
                        "uri": priced.offer.booking_url,
                    },
                }
            ],
        },
    }


def build_status_bubble(text: str) -> dict[str, object]:
    """Non-ticket trailing bubble for annotations that travel with a carousel
    (partial route failures) instead of a separate text message."""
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


def carousel_alt_text(region: str, offers: tuple[PricedOffer, ...]) -> str:
    """Notification-list text for a region carousel; LINE allows 1,500 chars
    and the LINE client enforces that limit before sending."""
    lowest = offers[0].reference_total_twd
    return f"{region}低價機票提醒：{len(offers)} 筆，最低 NT${lowest:,}"
