from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Protocol
from urllib.parse import urlencode
from weakref import ReferenceType, WeakKeyDictionary

import httpx

from .models import (
    DailyPriceBatch,
    DailyPriceItinerary,
    DailyPricePoint,
    RouteSearchResult,
    SearchRequest,
)
from .provider import FlightProviderError
from .store import NotificationStore

logger = logging.getLogger(__name__)

DAILY_PRICES_SOURCE = "台灣虎航 daily-prices API"
DAILY_PRICES_BASE_URL = "https://api-cms.tigerairtw.com"
BOOKING_BASE_URL = "https://booking.tigerairtw.com/"
SUPPORTED_ROUTES = frozenset(
    {
        ("TPE", "NRT"),
        ("TPE", "HND"),
        ("TPE", "KIX"),
        ("TPE", "FUK"),
        ("TPE", "OKA"),
    }
)
MAX_INVOCATION_REQUESTS = 10
MAX_DAILY_REQUESTS = 40
MAX_MANUAL_QUERIES = 3

# Uvicorn runs this service in one process/event loop. Providers created by
# separate app instances in that loop must still serialize upstream I/O.
_SHARED_SEARCH_LOCKS: WeakKeyDictionary[
    asyncio.AbstractEventLoop, ReferenceType[asyncio.Lock]
] = WeakKeyDictionary()
_SHARED_SEARCH_LOCKS_GUARD = threading.Lock()


def _shared_search_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _SHARED_SEARCH_LOCKS_GUARD:
        lock_reference = _SHARED_SEARCH_LOCKS.get(loop)
        lock = lock_reference() if lock_reference is not None else None
        if lock is None:
            lock = asyncio.Lock()
            # Keep both sides weak: after active searches finish, neither the
            # loop nor its lock is retained just by this shared table.
            _SHARED_SEARCH_LOCKS[loop] = ReferenceType(lock)
        return lock


class DailyPriceTransport(Protocol):
    async def fetch(
        self, origin: str, destination: str, since: date, until: date
    ) -> DailyPriceBatch: ...


class HttpDailyPriceTransport:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=DAILY_PRICES_BASE_URL,
            timeout=httpx.Timeout(20.0),
            transport=transport,
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def fetch(
        self, origin: str, destination: str, since: date, until: date
    ) -> DailyPriceBatch:
        try:
            response = await self._client.get(
                "/api/app/book/daily-prices",
                params={
                    "origin": origin,
                    "destination": destination,
                    "userCurrency": "TWD",
                    "pricingCurrency": "TWD",
                    "since": since.isoformat(),
                    "until": until.isoformat(),
                },
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise FlightProviderError(f"Tigerair daily-prices request failed: {error}") from error
        return DailyPriceBatch(
            origin=origin,
            destination=destination,
            prices=parse_daily_prices(payload, origin=origin, destination=destination),
            source=DAILY_PRICES_SOURCE,
            queried_at=self._clock(),
        )

    async def close(self) -> None:
        await self._client.aclose()


def parse_daily_prices(
    payload: Any, *, origin: str, destination: str
) -> dict[date, DailyPricePoint]:
    """Parse only price-calendar fields; never infer tax, availability, or flights."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise FlightProviderError("Tigerair daily-prices response has no data array.")
    parsed: dict[date, DailyPricePoint | None] = {}
    for item in payload["data"]:
        if not isinstance(item, dict):
            raise FlightProviderError("Tigerair daily-prices entry is not an object.")
        if item.get("origin") != origin or item.get("destination") != destination:
            raise FlightProviderError("Tigerair daily-prices response route mismatch.")
        try:
            price_date = date.fromisoformat(item.get("date", ""))
        except (TypeError, ValueError):
            continue
        amount = item.get("amount")
        currency = item.get("currency")
        invalid_price = (
            isinstance(amount, bool)
            or not isinstance(amount, int)
            or amount < 0
            or not isinstance(currency, str)
            or len(currency) != 3
            or not currency.isalpha()
        )
        if invalid_price:
            # A duplicate valid row cannot make an earlier malformed row harmless.
            if price_date in parsed:
                raise FlightProviderError(
                    "Tigerair daily-prices has malformed duplicate dates."
                )
            parsed[price_date] = None
            continue
        point = DailyPricePoint(
            date=price_date,
            amount=Decimal(amount),
            currency=currency.upper(),
        )
        if price_date in parsed and parsed[price_date] != point:
            raise FlightProviderError("Tigerair daily-prices has conflicting duplicate dates.")
        parsed[price_date] = point
    return {
        price_date: point
        for price_date, point in parsed.items()
        if point is not None and point.amount > 0
    }


def build_booking_url(
    origin: str, destination: str, departure_date: date, return_date: date
) -> str:
    query = urlencode(
        {
            "outbound": f"{origin}-{destination}",
            "departureDate": departure_date.isoformat(),
            "inbound": f"{destination}-{origin}",
            "returnDate": return_date.isoformat(),
            "adult": "1",
            "type": "roundTrip",
            "language": "zh-TW",
            "currencyCode": "TWD",
        }
    )
    return f"{BOOKING_BASE_URL}?{query}"


@dataclass(frozen=True)
class _RouteRequest:
    request: SearchRequest
    origin: str
    destination: str


class _QuotaExhausted(RuntimeError):
    pass


class TigerairDailyPriceProvider:
    """Batch, route-aware Tigerair price-calendar provider with a hard request budget."""

    def __init__(
        self, store: NotificationStore, transport: DailyPriceTransport
    ) -> None:
        self.store = store
        self.transport = transport

    @property
    def configured(self) -> bool:
        return True

    async def search(
        self,
        requests: tuple[SearchRequest, ...],
        *,
        manual: bool,
        now: datetime,
    ) -> tuple[RouteSearchResult, ...]:
        expanded = [
            _RouteRequest(request, origin.upper(), destination.upper())
            for request in requests
            for origin in request.origins
            for destination in request.destinations
        ]
        grouped: dict[tuple[str, str], list[_RouteRequest]] = {}
        results: dict[tuple[str, str, str], RouteSearchResult] = {}
        for item in expanded:
            key = (item.request.destination_id, item.origin, item.destination)
            route = (item.origin, item.destination)
            if route not in SUPPORTED_ROUTES:
                results[key] = RouteSearchResult(
                    destination_id=item.request.destination_id,
                    origin=item.origin,
                    destination=item.destination,
                    status="unsupported",
                    error_message="Tigerair does not cover this route.",
                )
            else:
                grouped.setdefault(route, []).append(item)
        if not grouped:
            return tuple(
                results[(item.request.destination_id, item.origin, item.destination)]
                for item in expanded
            )

        async with _shared_search_lock():
            if manual and not self.store.claim_manual_query(
                now.date(), now, daily_limit=MAX_MANUAL_QUERIES
            ):
                for item in expanded:
                    key = (item.request.destination_id, item.origin, item.destination)
                    if key not in results:
                        results[key] = _route_status(
                            item, "quota_exhausted", "Daily manual query limit reached."
                        )
                return tuple(
                    results[(item.request.destination_id, item.origin, item.destination)]
                    for item in expanded
                )

            invocation_requests = 0
            cache: dict[tuple[str, str, date, date], DailyPriceBatch] = {}

            async def fetch(
                origin: str, destination: str, since: date, until: date
            ) -> DailyPriceBatch:
                nonlocal invocation_requests
                key = (origin, destination, since, until)
                if key in cache:
                    return cache[key]
                if invocation_requests >= MAX_INVOCATION_REQUESTS:
                    raise _QuotaExhausted("Per-search request limit reached.")
                if not self.store.reserve_upstream_requests(
                    now.date(),
                    1,
                    now,
                    daily_limit=MAX_DAILY_REQUESTS,
                ):
                    raise _QuotaExhausted("Daily upstream request limit reached.")
                invocation_requests += 1
                batch = await self.transport.fetch(origin, destination, since, until)
                if batch.origin != origin or batch.destination != destination:
                    raise FlightProviderError("Tigerair transport returned the wrong route.")
                cache[key] = batch
                return batch

            for (origin, destination), route_requests in grouped.items():
                outbound_since = min(item.request.departure_start for item in route_requests)
                outbound_until = max(item.request.departure_end for item in route_requests)
                inbound_since = min(
                    item.request.departure_start + timedelta(days=item.request.trip_days)
                    for item in route_requests
                )
                inbound_until = max(
                    item.request.departure_end + timedelta(days=item.request.trip_days)
                    for item in route_requests
                )
                # Reverse direction has a different origin/destination, so each route
                # always needs one outbound and one inbound request when not cached.
                needed = 2
                used_today, _ = self.store.budget_usage(now.date())
                if (
                    invocation_requests + needed > MAX_INVOCATION_REQUESTS
                    or used_today + needed > MAX_DAILY_REQUESTS
                ):
                    for item in route_requests:
                        results[(item.request.destination_id, origin, destination)] = _route_status(
                            item, "quota_exhausted", "Insufficient source request budget."
                        )
                    continue
                try:
                    outbound = await fetch(
                        origin, destination, outbound_since, outbound_until
                    )
                    inbound = await fetch(
                        destination, origin, inbound_since, inbound_until
                    )
                except _QuotaExhausted as error:
                    for item in route_requests:
                        results[(item.request.destination_id, origin, destination)] = _route_status(
                            item, "quota_exhausted", str(error)
                        )
                    continue
                except Exception as error:
                    logger.warning(
                        "Tigerair daily-prices failed for %s-%s: %s",
                        origin,
                        destination,
                        error,
                    )
                    for item in route_requests:
                        results[(item.request.destination_id, origin, destination)] = _route_status(
                            item, "error", str(error)
                        )
                    continue
                for item in route_requests:
                    try:
                        offers = pair_daily_prices(
                            item.request,
                            origin=origin,
                            destination=destination,
                            outbound=outbound,
                            inbound=inbound,
                        )
                    except Exception as error:
                        logger.warning(
                            "Tigerair price pairing failed for %s-%s: %s",
                            origin,
                            destination,
                            error,
                        )
                        results[(item.request.destination_id, origin, destination)] = _route_status(
                            item, "error", f"Invalid daily-price pairing: {error}"
                        )
                        continue
                    results[(item.request.destination_id, origin, destination)] = RouteSearchResult(
                        destination_id=item.request.destination_id,
                        origin=origin,
                        destination=destination,
                        status="ok",
                        offers=offers,
                    )

        return tuple(
            results[(item.request.destination_id, item.origin, item.destination)]
            for item in expanded
        )

    async def close(self) -> None:
        close = getattr(self.transport, "close", None)
        if close is not None:
            await close()


def _route_status(
    item: _RouteRequest,
    status: str,
    message: str,
) -> RouteSearchResult:
    return RouteSearchResult(
        destination_id=item.request.destination_id,
        origin=item.origin,
        destination=item.destination,
        status=status,  # type: ignore[arg-type]
        error_message=message,
    )


def pair_daily_prices(
    request: SearchRequest,
    *,
    origin: str,
    destination: str,
    outbound: DailyPriceBatch,
    inbound: DailyPriceBatch,
) -> tuple[DailyPriceItinerary, ...]:
    """Pair only dates belonging to the same requested trip length."""
    offers: list[DailyPriceItinerary] = []
    current = request.departure_start
    while current <= request.departure_end:
        return_date = current + timedelta(days=request.trip_days)
        outbound_price = outbound.prices.get(current)
        inbound_price = inbound.prices.get(return_date)
        if outbound_price is not None and inbound_price is not None:
            source = outbound.source
            if inbound.source != outbound.source:
                source = f"{outbound.source}＋{inbound.source}"
            offers.append(
                DailyPriceItinerary(
                    origin=origin,
                    destination=destination,
                    departure_date=current,
                    return_date=return_date,
                    outbound_amount=outbound_price.amount,
                    outbound_currency=outbound_price.currency,
                    inbound_amount=inbound_price.amount,
                    inbound_currency=inbound_price.currency,
                    airline="台灣虎航",
                    source=source,
                    queried_at=max(outbound.queried_at, inbound.queried_at),
                    booking_url=build_booking_url(
                        origin, destination, current, return_date
                    ),
                )
            )
        current += timedelta(days=1)
    return tuple(offers)
