from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import date, datetime, time
from typing import Any, Callable, Iterable

import primp
from fast_flights import FlightQuery, Passengers, Query, create_query
from fast_flights.exceptions import FlightsNotFound
from fast_flights.parser import parse as parse_fast_flights

from .models import DateSearchResult, FlightOffer, SearchCriteria

logger = logging.getLogger(__name__)

GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
SOURCE = "Google Flights（fast-flights）"
_AIRLINE_CODE = re.compile(r"^[A-Z0-9]{2}$")

HtmlFetcher = Callable[[Query], str]
HtmlParser = Callable[[str], Any]


class _RetryableSourceError(RuntimeError):
    """A transient Google Flights response that is safe to retry."""


class FastFlightsProvider:
    """Search one route using fast-flights (Google Flights HTML)."""

    def __init__(
        self,
        *,
        fetch_html: HtmlFetcher | None = None,
        parse_html: HtmlParser | None = None,
        request_interval_seconds: float = 1.5,
        retry_delay_seconds: float = 2.0,
        per_request_timeout_seconds: float = 30.0,
        max_attempts: int = 2,
        jitter_factor: Callable[[], float] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        self._fetch_html = fetch_html or _default_fetch_html
        self._parse_html = parse_html or parse_fast_flights
        self._request_interval_seconds = max(0.0, request_interval_seconds)
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)
        self._per_request_timeout_seconds = per_request_timeout_seconds
        self._max_attempts = max_attempts
        self._jitter_factor = jitter_factor or (
            lambda: random.uniform(2.0 / 3.0, 4.0 / 3.0)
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
        max_stops: int = 0,
    ) -> tuple[DateSearchResult, ...]:
        result = await self._search_date(criteria, now, max_stops=max_stops)
        logger.info(
            "fast-flights search %s->%s: 1 date, max_stops=%s, %s",
            criteria.origin,
            criteria.destination,
            max_stops,
            result.status,
        )
        return (result,)

    async def close(self) -> None:
        return None

    async def _search_date(
        self,
        criteria: SearchCriteria,
        queried_at: datetime,
        *,
        max_stops: int,
    ) -> DateSearchResult:
        departure_date = criteria.date_start
        return_date = criteria.date_end
        query = build_query(
            criteria, departure_date, return_date, max_stops=max_stops
        )
        last_error: Exception | None = None
        for attempt in range(self._max_attempts):
            try:
                html = await asyncio.wait_for(
                    asyncio.to_thread(self._fetch_html, query),
                    timeout=self._per_request_timeout_seconds,
                )
                self._ensure_usable_html(html)
                try:
                    parsed = self._parse_html(html)
                except FlightsNotFound:
                    return DateSearchResult(
                        departure_date=departure_date,
                        return_date=return_date,
                        status="no_results",
                    )
                except TypeError as error:
                    # fast-flights raises TypeError when the page has no
                    # result payload (payload[3] is None). Treat it as
                    # "no flights", not as a source failure.
                    logger.debug(
                        "fast-flights no-result payload for %s on %s: %s",
                        criteria.origin,
                        departure_date,
                        error,
                    )
                    return DateSearchResult(
                        departure_date=departure_date,
                        return_date=return_date,
                        status="no_results",
                    )
                offers = self._parse_offers(
                    parsed,
                    criteria=criteria,
                    departure_date=departure_date,
                    return_date=return_date,
                    query=query,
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
            except Exception as error:  # noqa: BLE001 - classify then retry
                last_error = error
                if attempt + 1 < self._max_attempts:
                    logger.warning(
                        "fast-flights attempt %s/%s failed for %s on %s: %s",
                        attempt + 1,
                        self._max_attempts,
                        criteria.origin,
                        departure_date,
                        error,
                    )
                    if self._retry_delay_seconds > 0:
                        await asyncio.sleep(
                            self._wait_seconds(self._retry_delay_seconds)
                        )
        return DateSearchResult(
            departure_date=departure_date,
            return_date=return_date,
            status="error",
            error_message=str(last_error) if last_error is not None else "unknown error",
        )

    @staticmethod
    def _ensure_usable_html(html: str) -> None:
        if not html:
            raise _RetryableSourceError("Google Flights returned an empty response.")
        if "Verifying..." in html:
            raise _RetryableSourceError("Google Flights served a verification page.")
        if 'class="ds:1"' not in html:
            raise _RetryableSourceError(
                "Google Flights response has no result payload (possible challenge)."
            )

    def _parse_offers(
        self,
        parsed: Any,
        *,
        criteria: SearchCriteria,
        departure_date: date,
        return_date: date,
        query: Query,
        queried_at: datetime,
        max_stops: int,
    ) -> tuple[FlightOffer, ...]:
        metadata = getattr(parsed, "metadata", None)
        if metadata is None:
            return ()
        name_to_code: dict[str, str] = {}
        code_to_name: dict[str, str] = {}
        for airline in metadata.airlines:
            code = str(airline.code).upper()
            name = str(airline.name)
            if _AIRLINE_CODE.fullmatch(code):
                name_to_code[name] = code
                code_to_name.setdefault(code, name)

        allowed = set(criteria.airlines)
        offers: list[FlightOffer] = []
        seen: set[tuple[str, time, time, int]] = set()
        booking_url = query.url()
        for item in parsed:
            price = getattr(item, "price", None)
            if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
                continue
            # fast-flights only exposes outbound segments in item.flights.
            # The direct query rejects multi-segment outbound itineraries;
            # the return leg still relies on Google honoring max_stops=0.
            segments = getattr(item, "flights", None)
            max_segments = 1 if max_stops == 0 else 2
            if not isinstance(segments, list) or not (
                1 <= len(segments) <= max_segments
            ):
                continue
            segment_details: list[dict[str, object]] = []
            valid = True
            total_duration = 0
            previous_arrival: datetime | None = None
            for index, segment in enumerate(segments):
                from_code = str(
                    getattr(getattr(segment, "from_airport", None), "code", "")
                ).upper()
                to_code = str(
                    getattr(getattr(segment, "to_airport", None), "code", "")
                ).upper()
                if not from_code or not to_code:
                    valid = False
                    break
                departure = getattr(segment, "departure", None)
                arrival = getattr(segment, "arrival", None)
                departure_date_value = _date_from_tuple(
                    getattr(departure, "date", None)
                )
                departure_time = _time_from_tuple(
                    getattr(departure, "time", None)
                )
                arrival_date_value = _date_from_tuple(
                    getattr(arrival, "date", None)
                )
                arrival_time = _time_from_tuple(
                    getattr(arrival, "time", None)
                )
                duration = getattr(segment, "duration", None)
                if (
                    departure_date_value is None
                    or arrival_date_value is None
                    or departure_time is None
                    or arrival_time is None
                    or isinstance(duration, bool)
                    or not isinstance(duration, int)
                    or duration <= 0
                ):
                    valid = False
                    break
                if index == 0:
                    if (
                        from_code != criteria.origin
                        or departure_date_value != departure_date
                    ):
                        valid = False
                        break
                else:
                    previous = segment_details[-1]
                    if previous["to_code"] != from_code or previous_arrival is None:
                        valid = False
                        break
                    departure_dt = datetime.combine(
                        departure_date_value, departure_time
                    )
                    if departure_dt < previous_arrival:
                        valid = False
                        break
                    layover_minutes = int(
                        (departure_dt - previous_arrival).total_seconds() // 60
                    )
                    if layover_minutes < 0:
                        valid = False
                        break
                    total_duration += layover_minutes
                total_duration += duration
                previous_arrival = datetime.combine(
                    arrival_date_value, arrival_time
                )
                segment_details.append(
                    {
                        "from_code": from_code,
                        "to_code": to_code,
                        "departure_time": departure_time,
                        "arrival_time": arrival_time,
                        "duration": duration,
                    }
                )
            if not valid or not segment_details:
                continue
            if segment_details[-1]["to_code"] != criteria.destination:
                continue
            departure_time = segment_details[0]["departure_time"]
            arrival_time = segment_details[-1]["arrival_time"]
            if not isinstance(departure_time, time) or not isinstance(
                arrival_time, time
            ):
                continue
            if allowed:
                visible_codes = self._visible_airline_codes(item, name_to_code)
                if visible_codes is None:
                    logger.warning(
                        "Dropping itinerary with unverifiable airlines for %s on %s: %s",
                        criteria.origin,
                        departure_date,
                        getattr(item, "airlines", None),
                    )
                    continue
                if not visible_codes or not visible_codes <= allowed:
                    logger.warning(
                        "Dropping itinerary outside airline allowlist for %s on %s: %s",
                        criteria.origin,
                        departure_date,
                        sorted(visible_codes),
                    )
                    continue
                airline_code = _primary_code(item, visible_codes, name_to_code)
                airline = code_to_name.get(airline_code)
                if not airline:
                    names = getattr(item, "airlines", None)
                    airline = (
                        names[0] if isinstance(names, list) and names else airline_code
                    )
            else:
                identity = _unrestricted_airline_identity(
                    item, name_to_code, code_to_name
                )
                if identity is None:
                    logger.warning(
                        "Dropping itinerary without any airline identity for %s on %s: %s",
                        criteria.origin,
                        departure_date,
                        getattr(item, "airlines", None),
                    )
                    continue
                airline_code, airline = identity
            key = (airline_code or airline, departure_time, arrival_time, price)
            if key in seen:
                continue
            seen.add(key)
            offers.append(
                FlightOffer(
                    origin=criteria.origin,
                    destination=criteria.destination,
                    departure_date=departure_date,
                    return_date=return_date,
                    airline=airline,
                    airline_code=airline_code,
                    departure_time=departure_time,
                    arrival_time=arrival_time,
                    duration_minutes=total_duration,
                    total_price_twd=price,
                    booking_url=booking_url,
                    source=SOURCE,
                    queried_at=queried_at,
                    stops=1 if max_stops else 0,
                )
            )
        offers.sort(
            key=lambda offer: (
                offer.total_price_twd,
                offer.departure_time,
                offer.airline,
            )
        )
        return tuple(offers)

    @staticmethod
    def _visible_airline_codes(
        item: Any, name_to_code: dict[str, str]
    ) -> frozenset[str] | None:
        item_type = getattr(item, "type", None)
        if not isinstance(item_type, str):
            return None
        normalized_type = item_type.strip().upper()
        names = getattr(item, "airlines", None)
        if not isinstance(names, list):
            return None
        if normalized_type == "MULTI":
            # Every named airline must be resolved to a metadata code; the
            # caller then checks that all codes are in the user allowlist.
            if not names:
                return None
            codes: set[str] = set()
            for name in names:
                code = name_to_code.get(str(name))
                if code is None:
                    return None
                codes.add(code)
            return frozenset(codes) if codes else None
        if not _AIRLINE_CODE.fullmatch(normalized_type):
            return None
        codes = {normalized_type}
        for name in names:
            code = name_to_code.get(str(name))
            if code is None:
                return None
            codes.add(code)
        return frozenset(codes)


def build_query(
    criteria: SearchCriteria,
    departure_date: date,
    return_date: date,
    *,
    max_stops: int = 0,
) -> Query:
    if max_stops not in (0, 1):
        raise ValueError("max_stops must be 0 (direct) or 1 (one stop).")
    airlines = list(criteria.airlines) if criteria.airlines else None
    return create_query(
        flights=[
            FlightQuery(
                date=departure_date.isoformat(),
                from_airport=criteria.origin,
                to_airport=criteria.destination,
                max_stops=max_stops,
                airlines=airlines,
            ),
            FlightQuery(
                date=return_date.isoformat(),
                from_airport=criteria.destination,
                to_airport=criteria.origin,
                max_stops=max_stops,
                airlines=airlines,
            ),
        ],
        seat="economy",
        trip="round-trip",
        passengers=Passengers(adults=1),
        language="zh-TW",
        currency="TWD",
        max_stops=max_stops,
    )


def _unrestricted_airline_identity(
    item: Any,
    name_to_code: dict[str, str],
    code_to_name: dict[str, str],
) -> tuple[str, str] | None:
    """Best-effort (airline_code, airline_name) for unrestricted searches.

    Accepts airlines outside the repository catalog and multi-carrier
    itineraries whose names cannot all be mapped to metadata codes. Returns
    None only when no airline identity is available at all.
    """
    item_type = getattr(item, "type", None)
    normalized_type = item_type.strip().upper() if isinstance(item_type, str) else ""
    raw_names = getattr(item, "airlines", None)
    names: list[str] = []
    if isinstance(raw_names, list):
        for raw_name in raw_names:
            text = str(raw_name).strip()
            if text:
                names.append(text)
    code = ""
    if _AIRLINE_CODE.fullmatch(normalized_type):
        code = normalized_type
    else:
        for name in names:
            mapped = name_to_code.get(name)
            if mapped:
                code = mapped
                break
    airline = code_to_name.get(code, "") if code else ""
    if not airline and names:
        airline = names[0]
    if not airline:
        airline = code
    if not code and not airline:
        return None
    return code, airline


def _primary_code(
    item: Any,
    visible_codes: Iterable[str],
    name_to_code: dict[str, str] | None = None,
) -> str:
    item_type = str(getattr(item, "type", "")).strip().upper()
    if item_type in visible_codes:
        return item_type
    if name_to_code:
        names = getattr(item, "airlines", None)
        if isinstance(names, list):
            for name in names:
                code = name_to_code.get(str(name))
                if code in visible_codes:
                    return code
    return sorted(visible_codes)[0]


def _date_from_tuple(value: Any) -> date | None:
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        return None
    try:
        year, month, day = (int(part) for part in value)
        return date(year, month, day)
    except (TypeError, ValueError):
        return None


def _time_from_tuple(value: Any) -> time | None:
    if not isinstance(value, (tuple, list)) or not value:
        return None
    try:
        hour = 0 if value[0] is None else int(value[0])
        minute_value = value[1] if len(value) > 1 else None
        minute = 0 if minute_value is None else int(minute_value)
        return time(hour, minute)
    except (TypeError, ValueError):
        return None


def _default_fetch_html(query: Query) -> str:
    # fast-flights uses a fresh primp client per query; keep the same pattern
    # so the Rust client is never shared across worker threads. The client is
    # short-lived and garbage-collected after the response is parsed.
    client = primp.Client(
        impersonate="chrome_145",
        impersonate_os="macos",
        referer=True,
        timeout=20,
    )
    response = client.get(GOOGLE_FLIGHTS_URL, params=query.params())
    if response.status_code != 200:
        raise RuntimeError(f"Google Flights returned HTTP {response.status_code}.")
    return response.text
