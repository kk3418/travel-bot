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

from .models import DateSearchResult, FlightOffer, SearchPlan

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
        plan: SearchPlan,
        *,
        now: datetime,
    ) -> tuple[DateSearchResult, ...]:
        results: list[DateSearchResult] = []
        for departure_date in plan.departure_dates:
            results.append(await self._search_date(plan, departure_date, now))
        statuses = [result.status for result in results]
        logger.info(
            "fast-flights search %s->%s: %d date(s), %d ok, %d no_results, %d errors",
            plan.origin,
            plan.destination,
            len(results),
            statuses.count("ok"),
            statuses.count("no_results"),
            statuses.count("error"),
        )
        return tuple(results)

    async def close(self) -> None:
        return None

    async def _search_date(
        self,
        plan: SearchPlan,
        departure_date: date,
        queried_at: datetime,
    ) -> DateSearchResult:
        return_date = plan.return_date(departure_date)
        query = build_query(plan, departure_date, return_date)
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
                        plan.origin,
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
                    plan=plan,
                    departure_date=departure_date,
                    return_date=return_date,
                    query=query,
                    queried_at=queried_at,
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
                        plan.origin,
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
        plan: SearchPlan,
        departure_date: date,
        return_date: date,
        query: Query,
        queried_at: datetime,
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

        allowed = set(plan.airlines)
        offers: list[FlightOffer] = []
        seen: set[tuple[str, time, time, int]] = set()
        booking_url = query.url()
        for item in parsed:
            price = getattr(item, "price", None)
            if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
                continue
            segments = getattr(item, "flights", None)
            if not isinstance(segments, list) or not (1 <= len(segments) <= 2):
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
                        from_code != plan.origin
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
            if segment_details[-1]["to_code"] != plan.destination:
                continue
            departure_time = segment_details[0]["departure_time"]
            arrival_time = segment_details[-1]["arrival_time"]
            if not isinstance(departure_time, time) or not isinstance(
                arrival_time, time
            ):
                continue
            visible_codes = self._visible_airline_codes(item, name_to_code)
            if visible_codes is None:
                logger.warning(
                    "Dropping itinerary with unverifiable airlines for %s on %s: %s",
                    plan.origin,
                    departure_date,
                    getattr(item, "airlines", None),
                )
                continue
            if not visible_codes or not visible_codes <= allowed:
                logger.warning(
                    "Dropping itinerary outside airline allowlist for %s on %s: %s",
                    plan.origin,
                    departure_date,
                    sorted(visible_codes),
                )
                continue
            airline_code = _primary_code(item, visible_codes)
            airline = code_to_name.get(airline_code)
            if not airline:
                names = getattr(item, "airlines", None)
                airline = names[0] if isinstance(names, list) and names else airline_code
            key = (airline_code, departure_time, arrival_time, price)
            if key in seen:
                continue
            seen.add(key)
            offers.append(
                FlightOffer(
                    origin=plan.origin,
                    destination=plan.destination,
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
        if normalized_type == "MULTI":
            # A multi-airline itinerary cannot be attributed to one visible
            # carrier; the strict allowlist rule drops it.
            return None
        if not _AIRLINE_CODE.fullmatch(normalized_type):
            return None
        codes = {normalized_type}
        names = getattr(item, "airlines", None)
        if not isinstance(names, list):
            return None
        for name in names:
            code = name_to_code.get(str(name))
            if code is None:
                return None
            codes.add(code)
        return frozenset(codes)


def build_query(plan: SearchPlan, departure_date: date, return_date: date) -> Query:
    return create_query(
        flights=[
            FlightQuery(
                date=departure_date.isoformat(),
                from_airport=plan.origin,
                to_airport=plan.destination,
                max_stops=1,
                airlines=list(plan.airlines),
            ),
            FlightQuery(
                date=return_date.isoformat(),
                from_airport=plan.destination,
                to_airport=plan.origin,
                max_stops=1,
                airlines=list(plan.airlines),
            ),
        ],
        seat="economy",
        trip="round-trip",
        passengers=Passengers(adults=1),
        language="zh-TW",
        currency="TWD",
        max_stops=1,
    )


def _primary_code(item: Any, visible_codes: Iterable[str]) -> str:
    item_type = str(getattr(item, "type", "")).strip().upper()
    if item_type in visible_codes:
        return item_type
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
