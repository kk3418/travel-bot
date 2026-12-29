"""Skyscanner search transport adapter, response parser and offers provider.

The public Skyscanner site populates its flight results page from the
internal ``web-unified-search`` radar API (POST create + GET poll).  This
module builds the round-trip query, converts a complete radar response into
the repository's ``FlightOffer`` contract and runs the retry/timeout loop.
The pure-HTTP transport and raw Chromium fallback live in
``skyscanner_transport`` / ``skyscanner_browser``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, time as datetime_time
from decimal import Decimal, ROUND_CEILING
from typing import Any, Callable

from .bot.texts import CODESHARE_TAG_PREFIX
from .codes import AIRLINE_PATTERN as _AIRLINE_CODE
from .models import DateSearchResult, FlightOffer, SearchCriteria
from .sources import SOURCE_LABELS, SOURCE_SKYSCANNER

logger = logging.getLogger(__name__)

SKYSCANNER_BASE_URL = "https://www.skyscanner.com.tw"
RADAR_SEARCH_PATH = "/g/radar/api/v2/web-unified-search"
SOURCE = SOURCE_LABELS[SOURCE_SKYSCANNER]
QUERY_LOCALE = "zh-TW"
QUERY_CURRENCY = "TWD"
QUERY_MARKET = "TW"
_HTTP_STATUS_PATTERN = re.compile(r"HTTP (\d{3})")


class SkyscannerSourceError(RuntimeError):
    """A retryable Skyscanner response or transport error."""


class SkyscannerBlocked(SkyscannerSourceError):
    """Skyscanner's bot protection rejected the session/request."""


@dataclass(frozen=True)
class SkyscannerQuery:
    origin: str
    destination: str
    departure_date: date
    return_date: date
    locale: str = QUERY_LOCALE
    currency: str = QUERY_CURRENCY
    market: str = QUERY_MARKET

    def url(self) -> str:
        return (
            f"{SKYSCANNER_BASE_URL}/transport/flights/"
            f"{self.origin.lower()}/{self.destination.lower()}/"
            f"{self.departure_date:%y%m%d}/{self.return_date:%y%m%d}/"
            f"?adults=1&currency={self.currency}&locale={self.locale}"
        )

    def create_body(
        self, origin_entity_id: str, destination_entity_id: str
    ) -> dict[str, Any]:
        return {
            "cabinClass": "ECONOMY",
            "childAges": [],
            "adults": 1,
            "legs": [
                {
                    "legOrigin": {
                        "@type": "entity",
                        "entityId": origin_entity_id,
                    },
                    "legDestination": {
                        "@type": "entity",
                        "entityId": destination_entity_id,
                    },
                    "dates": {
                        "@type": "date",
                        "year": str(self.departure_date.year),
                        "month": str(self.departure_date.month),
                        "day": str(self.departure_date.day),
                    },
                },
                {
                    "legOrigin": {
                        "@type": "entity",
                        "entityId": destination_entity_id,
                    },
                    "legDestination": {
                        "@type": "entity",
                        "entityId": origin_entity_id,
                    },
                    "dates": {
                        "@type": "date",
                        "year": str(self.return_date.year),
                        "month": str(self.return_date.month),
                        "day": str(self.return_date.day),
                    },
                },
            ],
        }


@dataclass(frozen=True)
class SkyscannerPage:
    """A complete radar payload (create or final poll)."""

    payload: dict[str, Any] | None = None


@dataclass
class _SearchFetchState:
    """Per-search transport state shared across provider attempts."""

    fallback_attempted: bool = False


def build_query(
    criteria: SearchCriteria,
    departure_date: date,
    return_date: date,
) -> SkyscannerQuery:
    """Build the fixed round-trip Skyscanner query for one date pair."""
    return SkyscannerQuery(
        origin=criteria.origin,
        destination=criteria.destination,
        departure_date=departure_date,
        return_date=return_date,
    )


def _airport_code(node: Any) -> str | None:
    if not isinstance(node, dict):
        return None
    for key in ("displayCode", "id"):
        raw = node.get(key)
        if isinstance(raw, str) and raw.strip():
            code = raw.strip().upper()
            if len(code) == 3 and code.isalpha():
                return code
    return None


def _parse_local_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return None
    return parsed


def _airline_code(carrier: Any) -> str | None:
    if not isinstance(carrier, dict):
        return None
    raw = carrier.get("displayCode")
    if not isinstance(raw, str) or not raw.strip():
        raw = carrier.get("alternateId")
    if not isinstance(raw, str) or not raw.strip():
        return None
    code = raw.strip().upper()
    if not _AIRLINE_CODE.fullmatch(code):
        return None
    return code


def _airline_name(carrier: Any, code: str) -> str:
    if isinstance(carrier, dict):
        raw = carrier.get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return code


def _price_twd(item: dict[str, Any]) -> int | None:
    price = item.get("price")
    if not isinstance(price, dict):
        return None
    for container in (price, item):
        for key in ("currencyCode", "currency"):
            if key in container:
                raw_currency = container.get(key)
                if not isinstance(raw_currency, str):
                    return None
                if raw_currency.strip().upper() != QUERY_CURRENCY:
                    return None
    raw = price.get("raw")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw <= 0:
        return None
    try:
        rounded = int(
            Decimal(str(raw)).to_integral_value(rounding=ROUND_CEILING)
        )
    except Exception:
        return None
    return rounded if rounded > 0 else None


@dataclass(frozen=True)
class _ParsedLeg:
    stop_count: int
    departure_time: datetime_time
    arrival_time: datetime_time
    duration_minutes: int
    departure_date: date
    origin: str
    destination: str


@dataclass(frozen=True)
class _OutboundAirline:
    code: str
    name: str
    codeshare_tag: str
    visible_codes: frozenset[str]


def _parse_leg(
    leg: Any,
    *,
    expected_origin: str,
    expected_destination: str,
    expected_date: date,
    validate_carriers: bool,
) -> tuple[_ParsedLeg, _OutboundAirline | None] | None:
    if not isinstance(leg, dict):
        return None
    origin = _airport_code(leg.get("origin"))
    destination = _airport_code(leg.get("destination"))
    if origin != expected_origin or destination != expected_destination:
        return None
    departure = _parse_local_datetime(leg.get("departure"))
    arrival = _parse_local_datetime(leg.get("arrival"))
    if departure is None or arrival is None:
        return None
    if departure.date() != expected_date or arrival < departure:
        return None
    duration = leg.get("durationInMinutes")
    if (
        isinstance(duration, bool)
        or not isinstance(duration, int)
        or duration <= 0
    ):
        return None
    segments = leg.get("segments")
    stop_count = leg.get("stopCount")
    if not isinstance(segments, list) or not segments:
        return None
    if (
        isinstance(stop_count, bool)
        or not isinstance(stop_count, int)
        or stop_count < 0
        or stop_count != len(segments) - 1
    ):
        return None

    previous_arrival: datetime | None = None
    previous_airport: str | None = None
    first_marketing_code = ""
    first_marketing_name = ""
    outbound_codes: set[str] = set()
    operators: list[tuple[str, str]] = []
    seen_operator_codes: set[str] = set()

    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            return None
        seg_origin = _airport_code(segment.get("origin"))
        seg_destination = _airport_code(segment.get("destination"))
        if seg_origin is None or seg_destination is None:
            return None
        if index == 0:
            if seg_origin != expected_origin:
                return None
        elif previous_airport != seg_origin:
            return None
        if index == len(segments) - 1 and seg_destination != expected_destination:
            return None
        seg_departure = _parse_local_datetime(segment.get("departure"))
        seg_arrival = _parse_local_datetime(segment.get("arrival"))
        if (
            seg_departure is None
            or seg_arrival is None
            or seg_arrival < seg_departure
        ):
            return None
        if previous_arrival is not None and seg_departure < previous_arrival:
            return None
        previous_arrival = seg_arrival
        previous_airport = seg_destination

        if validate_carriers:
            marketing = segment.get("marketingCarrier")
            marketing_code = _airline_code(marketing)
            if marketing_code is None:
                return None
            marketing_name = _airline_name(marketing, marketing_code)
            outbound_codes.add(marketing_code)
            if index == 0:
                first_marketing_code = marketing_code
                first_marketing_name = marketing_name
            operating = segment.get("operatingCarrier")
            if operating is not None:
                operating_code = _airline_code(operating)
                if operating_code is None:
                    return None
                outbound_codes.add(operating_code)
                if (
                    operating_code != marketing_code
                    and operating_code not in seen_operator_codes
                ):
                    seen_operator_codes.add(operating_code)
                    operators.append(
                        (
                            operating_code,
                            _airline_name(operating, operating_code),
                        )
                    )

    parsed_leg = _ParsedLeg(
        stop_count=stop_count,
        departure_time=departure.time().replace(
            second=0, microsecond=0, tzinfo=None
        ),
        arrival_time=arrival.time().replace(
            second=0, microsecond=0, tzinfo=None
        ),
        duration_minutes=duration,
        departure_date=departure.date(),
        origin=origin,
        destination=destination,
    )
    if not validate_carriers:
        return parsed_leg, None
    tag = (
        f"{CODESHARE_TAG_PREFIX}{'、'.join(name for _, name in operators)}"
        if operators
        else ""
    )
    airline = _OutboundAirline(
        code=first_marketing_code,
        name=first_marketing_name,
        codeshare_tag=tag,
        visible_codes=frozenset(outbound_codes),
    )
    return parsed_leg, airline


def _offer_from_item(
    item: Any,
    *,
    criteria: SearchCriteria,
    departure_date: date,
    return_date: date,
    queried_at: datetime,
    booking_url: str,
    max_stops: int | None,
) -> FlightOffer | None:
    if not isinstance(item, dict):
        return None
    if bool(item.get("isSelfTransfer")):
        return None
    price = _price_twd(item)
    if price is None:
        return None
    legs = item.get("legs")
    if not isinstance(legs, list) or len(legs) != 2:
        return None
    outbound_result = _parse_leg(
        legs[0],
        expected_origin=criteria.origin,
        expected_destination=criteria.destination,
        expected_date=departure_date,
        validate_carriers=True,
    )
    if outbound_result is None:
        return None
    outbound, airline = outbound_result
    assert airline is not None
    return_result = _parse_leg(
        legs[1],
        expected_origin=criteria.destination,
        expected_destination=criteria.origin,
        expected_date=return_date,
        validate_carriers=False,
    )
    if return_result is None:
        return None
    returning, _ = return_result
    if max_stops is not None and (
        outbound.stop_count > max_stops or returning.stop_count > max_stops
    ):
        return None
    allowed = set(criteria.airlines)
    if allowed and not (airline.visible_codes & allowed):
        return None
    return FlightOffer(
        origin=criteria.origin,
        destination=criteria.destination,
        departure_date=departure_date,
        return_date=return_date,
        airline=airline.name,
        airline_code=airline.code,
        airline_tag=airline.codeshare_tag,
        departure_time=outbound.departure_time,
        arrival_time=outbound.arrival_time,
        duration_minutes=outbound.duration_minutes,
        return_departure_time=returning.departure_time,
        return_arrival_time=returning.arrival_time,
        return_duration_minutes=returning.duration_minutes,
        total_price_twd=price,
        booking_url=booking_url,
        source=SOURCE,
        queried_at=queried_at,
        stops=outbound.stop_count,
    )


def parse_skyscanner_offers(
    payload: Any,
    *,
    criteria: SearchCriteria,
    departure_date: date,
    return_date: date,
    queried_at: datetime,
    max_stops: int | None = None,
) -> tuple[FlightOffer, ...]:
    """Convert a complete radar payload into deduped, price-sorted offers."""
    if not isinstance(payload, dict):
        raise SkyscannerSourceError("Skyscanner response is malformed.")
    context = payload.get("context")
    if not isinstance(context, dict) or context.get("status") != "complete":
        raise SkyscannerSourceError(
            "Skyscanner response did not report a complete search."
        )
    itineraries = payload.get("itineraries")
    if not isinstance(itineraries, dict):
        raise SkyscannerSourceError(
            "Skyscanner response is missing itineraries."
        )
    results = itineraries.get("results")
    if not isinstance(results, list):
        raise SkyscannerSourceError(
            "Skyscanner response is missing itinerary results."
        )
    query = build_query(criteria, departure_date, return_date)
    booking_url = query.url()
    offers: list[FlightOffer] = []
    seen: set[tuple[object, ...]] = set()
    for item in results:
        offer = _offer_from_item(
            item,
            criteria=criteria,
            departure_date=departure_date,
            return_date=return_date,
            queried_at=queried_at,
            booking_url=booking_url,
            max_stops=max_stops,
        )
        if offer is None:
            continue
        key = (
            offer.airline_code or offer.airline,
            offer.departure_time,
            offer.arrival_time,
            offer.total_price_twd,
            offer.stops,
            offer.airline_tag,
        )
        if key in seen:
            continue
        seen.add(key)
        offers.append(offer)
    offers.sort(
        key=lambda offer: (
            offer.total_price_twd,
            offer.departure_time,
            offer.airline,
        )
    )
    return tuple(offers)


def _safe_failure_reason(error: Exception | None) -> str:
    if error is None:
        return "unknown"
    text = str(error)
    lowered = text.casefold()
    if isinstance(error, TimeoutError) or "逾時" in text or "timeout" in lowered:
        return "timeout"
    if "captcha" in lowered or "反爬" in text:
        return "captcha"
    if "fallback" in lowered:
        return "fallback_failed"
    match = _HTTP_STATUS_PATTERN.search(text)
    if match:
        return f"http_{match.group(1)}"
    if "malformed" in lowered or "missing" in lowered or "unexpected shape" in lowered:
        return "malformed"
    if "did not report a complete" in lowered or "unknown search status" in lowered:
        return "incomplete"
    if "did not match" in lowered:
        return "route_mismatch"
    return "request_failed"


def _default_browser_fetch(
    query: SkyscannerQuery, timeout_seconds: float
) -> SkyscannerPage:
    from .skyscanner_browser import fetch_page_with_browser

    return fetch_page_with_browser(query, timeout_seconds=timeout_seconds)


class SkyscannerProvider:
    """Search one round-trip route using Skyscanner's radar API."""

    def __init__(
        self,
        *,
        fetch_page: Callable[[SkyscannerQuery], SkyscannerPage] | None = None,
        parse_page: Callable[..., tuple[FlightOffer, ...]] | None = None,
        transport: Any | None = None,
        retry_delay_seconds: float = 2.0,
        per_request_timeout_seconds: float = 45.0,
        max_attempts: int = 2,
        jitter_factor: Callable[[], float] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)
        self._per_request_timeout_seconds = per_request_timeout_seconds
        self._max_attempts = max_attempts
        self._jitter_factor = jitter_factor or (
            lambda: random.uniform(2.0 / 3.0, 4.0 / 3.0)
        )
        self._fetch_page = fetch_page
        self._parse_page = parse_page or parse_skyscanner_offers
        self._transport = transport

    def _invoke_fetch(
        self,
        query: SkyscannerQuery,
        timeout_seconds: float,
        state: _SearchFetchState,
    ) -> SkyscannerPage:
        if self._fetch_page is not None:
            return self._fetch_page(query)
        if self._transport is None:
            from .skyscanner_transport import SkyscannerHttpTransport

            self._transport = SkyscannerHttpTransport()
        return self._transport.fetch(
            query, timeout_seconds=timeout_seconds, state=state
        )

    def _wait_seconds(self, base: float) -> float:
        if base <= 0:
            return 0.0
        return base * self._jitter_factor()

    @property
    def configured(self) -> bool:
        return True

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]:
        result = await self._search_date(criteria, now, max_stops=max_stops)
        logger.info(
            "Skyscanner search %s->%s: 1 date, max_stops=%s, %s",
            criteria.origin,
            criteria.destination,
            max_stops,
            result.status,
        )
        return (result,)

    async def close(self) -> None:
        if self._transport is not None:
            self._transport.close()

    async def _search_date(
        self,
        criteria: SearchCriteria,
        queried_at: datetime,
        *,
        max_stops: int | None,
    ) -> DateSearchResult:
        departure_date = criteria.date_start
        return_date = criteria.date_end
        query = build_query(criteria, departure_date, return_date)
        overall_timeout = max(0.01, float(self._per_request_timeout_seconds))
        overall_deadline = time.monotonic() + overall_timeout
        timeout_message = (
            f"Skyscanner 查詢逾時（超過 {overall_timeout:g} 秒）。"
        )
        last_error: Exception | None = None
        fetch_state = _SearchFetchState()
        for attempt in range(self._max_attempts):
            if fetch_state.fallback_attempted:
                break
            remaining = overall_deadline - time.monotonic()
            if remaining <= 0:
                if last_error is None:
                    last_error = TimeoutError(timeout_message)
                break
            try:
                page = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._invoke_fetch, query, remaining, fetch_state
                    ),
                    timeout=remaining,
                )
                offers = self._parse_page(
                    page.payload,
                    criteria=criteria,
                    departure_date=departure_date,
                    return_date=return_date,
                    queried_at=queried_at,
                    max_stops=max_stops,
                )
                if offers:
                    return DateSearchResult(
                        departure_date=departure_date,
                        return_date=return_date,
                        status="ok",
                        offers=offers,
                    )
                return DateSearchResult(
                    departure_date=departure_date,
                    return_date=return_date,
                    status="no_results",
                )
            except asyncio.TimeoutError:
                last_error = TimeoutError(timeout_message)
            except Exception as error:  # noqa: BLE001 - classify then retry
                last_error = error
            if fetch_state.fallback_attempted:
                logger.warning(
                    "Skyscanner search %s->%s failed reason=fallback_failed",
                    criteria.origin,
                    criteria.destination,
                )
                break
            if attempt + 1 < self._max_attempts:
                remaining_after = overall_deadline - time.monotonic()
                if remaining_after <= 0:
                    break
                delay = (
                    self._wait_seconds(self._retry_delay_seconds)
                    if self._retry_delay_seconds > 0
                    else 0.0
                )
                if delay >= remaining_after:
                    break
                logger.warning(
                    "Skyscanner attempt %s/%s failed for %s on %s: reason=%s",
                    attempt + 1,
                    self._max_attempts,
                    criteria.origin,
                    departure_date,
                    _safe_failure_reason(last_error),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        error_message = (
            str(last_error) if last_error is not None else "unknown error"
        ).strip()
        if not error_message:
            error_message = (
                type(last_error).__name__
                if last_error is not None
                else "unknown error"
            )
        if not fetch_state.fallback_attempted:
            logger.warning(
                "Skyscanner search %s->%s failed reason=%s",
                criteria.origin,
                criteria.destination,
                _safe_failure_reason(last_error),
            )
        return DateSearchResult(
            departure_date=departure_date,
            return_date=return_date,
            status="error",
            error_message=error_message,
        )


__all__ = [
    "RADAR_SEARCH_PATH",
    "SKYSCANNER_BASE_URL",
    "SOURCE",
    "SkyscannerBlocked",
    "SkyscannerPage",
    "SkyscannerProvider",
    "SkyscannerQuery",
    "SkyscannerSourceError",
    "_SearchFetchState",
    "build_query",
    "parse_skyscanner_offers",
]
