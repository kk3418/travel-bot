from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Callable, Iterable

import primp
from fast_flights import FlightQuery, Passengers, Query, create_query
from fast_flights.exceptions import FlightsNotFound
from fast_flights.model import (
    Airline,
    Airport,
    Alliance,
    CarbonEmission,
    Flights,
    JsMetadata,
    SimpleDatetime,
    SingleFlight,
)
from fast_flights.parser import ResultList
from selectolax.lexbor import LexborHTMLParser

from .bot.texts import CODESHARE_TAG_PREFIX
from .codes import AIRLINE_PATTERN as _AIRLINE_CODE
from .models import DateSearchResult, FlightOffer, SearchCriteria

logger = logging.getLogger(__name__)

GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
SOURCE = "Google Flights（fast-flights）"

HtmlFetcher = Callable[[Query], str]
HtmlParser = Callable[[str], Any]


@dataclass(frozen=True)
class _Carrier:
    code: str
    name: str | None = None


@dataclass(frozen=True)
class _SegmentAirlineDetails:
    marketing: tuple[_Carrier, ...]
    operating: _Carrier | None
    valid: bool


@dataclass
class _DetailedSingleFlight(SingleFlight):
    # Marketing/operating carriers from the raw Google payload segment
    # ([15] and [22]); fast-flights only exposes the operating carrier.
    airline_details: _SegmentAirlineDetails | None = None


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
                        "airline_details": getattr(
                            segment, "airline_details", None
                        ),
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
            raw_details, raw_state = _segment_raw_details(segment_details)
            if allowed:
                identity, drop_reason = self._restricted_airline_identity(
                    item,
                    raw_details,
                    raw_state,
                    allowed=allowed,
                    name_to_code=name_to_code,
                    code_to_name=code_to_name,
                )
                if identity is None:
                    logger.warning(
                        "Dropping itinerary (%s) for %s on %s: item_airlines=%s",
                        drop_reason,
                        criteria.origin,
                        departure_date,
                        getattr(item, "airlines", None),
                    )
                    continue
                airline_code, airline, airline_tag = identity
            else:
                if raw_state == "valid":
                    assert raw_details is not None
                    identity = _raw_airline_identity(raw_details, code_to_name)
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
                airline_code, airline, airline_tag = identity
            key = (
                airline_code or airline,
                departure_time,
                arrival_time,
                price,
                airline_tag,
            )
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
                    airline_tag=airline_tag,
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

    def _restricted_airline_identity(
        self,
        item: Any,
        raw_details: list[_SegmentAirlineDetails] | None,
        raw_state: str,
        *,
        allowed: set[str],
        name_to_code: dict[str, str],
        code_to_name: dict[str, str],
    ) -> tuple[tuple[str, str, str] | None, str]:
        if raw_state == "valid":
            assert raw_details is not None
            matched = any(
                any(carrier.code in allowed for carrier in detail.marketing)
                or detail.operating is not None
                and detail.operating.code in allowed
                for detail in raw_details
            )
            if not matched:
                return (
                    None,
                    f"no marketing/operating carriers in allowlist {sorted(allowed)}",
                )
            return _raw_airline_identity(raw_details, code_to_name), ""
        if raw_state == "malformed":
            return None, "unverifiable marketing/operating carrier data"

        visible_codes = self._visible_airline_codes(item, name_to_code)
        if visible_codes is None:
            return None, "unverifiable airlines"
        if not visible_codes:
            return None, "no visible airlines"
        if not (visible_codes & allowed):
            return (
                None,
                f"airlines outside allowlist {sorted(visible_codes)}",
            )
        airline_code = _primary_code(item, visible_codes, name_to_code)
        airline = code_to_name.get(airline_code)
        if not airline:
            names = getattr(item, "airlines", None)
            airline = (
                names[0] if isinstance(names, list) and names else airline_code
            )
        return (airline_code, airline, ""), ""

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
            # caller accepts when any visible code intersects the allowlist.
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
    # Airline restrictions are applied locally after parsing every Google
    # result (marketing OR operating carrier on any segment). Sending a
    # Google airline filter would hide operating-carrier matches because
    # Google's filter follows the marketing carrier.
    return create_query(
        flights=[
            FlightQuery(
                date=departure_date.isoformat(),
                from_airport=criteria.origin,
                to_airport=criteria.destination,
                max_stops=max_stops,
                airlines=None,
            ),
            FlightQuery(
                date=return_date.isoformat(),
                from_airport=criteria.destination,
                to_airport=criteria.origin,
                max_stops=max_stops,
                airlines=None,
            ),
        ],
        seat="economy",
        trip="round-trip",
        passengers=Passengers(adults=1),
        language="zh-TW",
        currency="TWD",
        max_stops=max_stops,
    )


def _segment_raw_details(
    segment_details: list[dict[str, object]],
) -> tuple[list[_SegmentAirlineDetails] | None, str]:
    """Classify parsed per-segment marketing/operating carrier details.

    Returns (details, "valid"), (None, "missing") when no segment carries raw
    details (legacy fixtures), or (None, "malformed") when any segment is
    incomplete or invalid.
    """
    raw_details = [entry.get("airline_details") for entry in segment_details]
    if not any(detail is not None for detail in raw_details):
        return None, "missing"
    if not all(
        isinstance(detail, _SegmentAirlineDetails) for detail in raw_details
    ):
        return None, "malformed"
    details: list[_SegmentAirlineDetails] = [
        detail for detail in raw_details if isinstance(detail, _SegmentAirlineDetails)
    ]
    for detail in details:
        if not detail.valid or not detail.marketing or detail.operating is None:
            return None, "malformed"
    return details, "valid"


def _raw_airline_identity(
    details: list[_SegmentAirlineDetails],
    code_to_name: dict[str, str],
) -> tuple[str, str, str]:
    """Marketing primary carrier and shared operating tag from raw details."""
    primary = details[0].marketing[0]
    primary_name = _carrier_display_name(primary, code_to_name)
    shared_operators: list[_Carrier] = []
    for detail in details:
        assert detail.operating is not None
        marketing_codes = {carrier.code for carrier in detail.marketing}
        if detail.operating.code not in marketing_codes:
            shared_operators.append(detail.operating)
    if not shared_operators:
        return primary.code, primary_name, ""
    operator_names: list[str] = []
    seen_operator_codes: set[str] = set()
    for operating in shared_operators:
        if operating.code in seen_operator_codes:
            continue
        seen_operator_codes.add(operating.code)
        operator_names.append(_carrier_display_name(operating, code_to_name))
    tag = f"{CODESHARE_TAG_PREFIX}{'、'.join(operator_names)}"
    return primary.code, primary_name, tag


def _unrestricted_airline_identity(
    item: Any,
    name_to_code: dict[str, str],
    code_to_name: dict[str, str],
) -> tuple[str, str, str] | None:
    """Best-effort identity for unrestricted searches without valid raw data.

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
    return code, airline, ""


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


def _carrier_display_name(carrier: _Carrier, code_to_name: dict[str, str]) -> str:
    if carrier.name:
        return carrier.name
    return code_to_name.get(carrier.code) or carrier.code


def _parse_raw_carrier(entry: Any) -> _Carrier | None:
    if not isinstance(entry, (list, tuple)) or not entry:
        return None
    raw_code = entry[0]
    if not isinstance(raw_code, str):
        return None
    code = raw_code.strip().upper()
    if not _AIRLINE_CODE.fullmatch(code):
        return None
    raw_name = entry[3] if len(entry) > 3 else None
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    return _Carrier(code=code, name=name)


def _parse_segment_airline_details(raw_segment: Any) -> _SegmentAirlineDetails:
    if not isinstance(raw_segment, (list, tuple)):
        return _SegmentAirlineDetails(marketing=(), operating=None, valid=False)
    operating_raw = raw_segment[22] if len(raw_segment) > 22 else None
    operating = _parse_raw_carrier(operating_raw)
    marketing_raw = raw_segment[15] if len(raw_segment) > 15 else None
    if marketing_raw is None or marketing_raw == []:
        marketing = (operating,) if operating is not None else ()
        return _SegmentAirlineDetails(
            marketing=marketing,
            operating=operating,
            valid=operating is not None,
        )
    if not isinstance(marketing_raw, (list, tuple)):
        return _SegmentAirlineDetails(
            marketing=(), operating=operating, valid=False
        )
    marketing_carriers: list[_Carrier] = []
    valid = operating is not None
    for entry in marketing_raw:
        carrier = _parse_raw_carrier(entry)
        if carrier is None:
            valid = False
            break
        marketing_carriers.append(carrier)
    if not marketing_carriers:
        valid = False
    return _SegmentAirlineDetails(
        marketing=tuple(marketing_carriers),
        operating=operating,
        valid=valid,
    )


def _parse_time(value: Any) -> tuple[int, int]:
    padded = [*(value or []), None, None]
    return (int(padded[0] or 0), int(padded[1] or 0))


def parse_fast_flights(html: str) -> ResultList:
    """Parse Google Flights HTML with marketing/operating carrier details.

    fast_flights 3.1.0 only maps an itinerary's ``type``/``airlines`` to the
    operating carrier. The raw payload also carries marketing flights per
    segment (index 15) and operating flights (index 22); preserve both so the
    airline restriction can match marketing carriers and display codeshares.
    """
    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    return _parse_js(script.text())


def _parse_js(js: str) -> ResultList:
    data = js.split("data:", 1)[1].rsplit(",", 1)[0]
    if data.endswith("errorHasStatus: true"):
        raise FlightsNotFound("no flights found; received error")
    payload = json.loads(data)

    alliances: list[Alliance] = []
    metadata_airlines: list[Airline] = []
    alliances_data, airlines_data = (
        payload[7][1][0],
        payload[7][1][1],
    )
    for code, name in alliances_data:
        alliances.append(Alliance(code=code, name=name))
    for code, name in airlines_data:
        metadata_airlines.append(Airline(code=code, name=name))
    meta = JsMetadata(alliances=alliances, airlines=metadata_airlines)

    flights = ResultList()
    if payload[3][0] is None:
        return flights
    for k in payload[3][0]:
        flight = k[0]
        price = k[1][0][1]
        typ = flight[0]
        airline_names = flight[1]
        sg_flights: list[SingleFlight] = []
        for single_flight in flight[2]:
            from_airport = Airport(code=single_flight[3], name=single_flight[4])
            to_airport = Airport(code=single_flight[6], name=single_flight[5])
            departure = SimpleDatetime(
                date=tuple(single_flight[20]),
                time=_parse_time(single_flight[8]),
            )
            arrival = SimpleDatetime(
                date=tuple(single_flight[21]),
                time=_parse_time(single_flight[10]),
            )
            sg_flights.append(
                _DetailedSingleFlight(
                    from_airport=from_airport,
                    to_airport=to_airport,
                    departure=departure,
                    arrival=arrival,
                    duration=single_flight[11],
                    plane_type=single_flight[17],
                    airline_details=_parse_segment_airline_details(single_flight),
                )
            )
        extras = flight[22]
        flights.append(
            Flights(
                type=typ,
                price=price,
                airlines=airline_names,
                flights=sg_flights,
                carbon=CarbonEmission(
                    typical_on_route=extras[8],
                    emission=extras[7],
                ),
            )
        )
    flights.metadata = meta
    return flights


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
