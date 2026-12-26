from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, time as datetime_time
from typing import Any, Callable, Iterable

import primp
from selectolax.lexbor import LexborHTMLParser

from .bot.texts import CODESHARE_TAG_PREFIX
from .codes import AIRLINE_PATTERN as _AIRLINE_CODE
from .google_flights_query import FlightLegQuery, GoogleFlightsQuery
from .models import DateSearchResult, FlightOffer, SearchCriteria

logger = logging.getLogger(__name__)

GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
GOOGLE_FLIGHTS_RPC_URL = (
    "https://www.google.com/_/FlightsFrontendUi/data/"
    "travel.frontend.flights.FlightsFrontendService/GetShoppingResults"
)
SOURCE = "Google Flights"
_RPC_MORE_FLAG = 1
_RPC_JSPB_HEADER = '["zh-TW","TW","TWD",1,null,[-480],null,null,7,[]]'

FetchPage = Callable[[GoogleFlightsQuery], "GoogleFlightsPage"]
ParsePage = Callable[["GoogleFlightsPage"], "ParsedResultList"]


@dataclass(frozen=True)
class _Carrier:
    code: str
    name: str | None = None


@dataclass(frozen=True)
class _SegmentAirlineDetails:
    marketing: tuple[_Carrier, ...]
    operating: _Carrier | None
    valid: bool


@dataclass(frozen=True)
class GoogleFlightsPage:
    """A fetched Google Flights search page and its shopping RPC responses."""

    html: str
    rpc_responses: tuple[str, ...] = ()


@dataclass
class ParsedAirline:
    code: str
    name: str


@dataclass
class ParsedMetadata:
    airlines: list[ParsedAirline] = field(default_factory=list)
    alliances: list[Any] = field(default_factory=list)


@dataclass
class ParsedAirport:
    code: str
    name: str


@dataclass
class ParsedDatetime:
    date: Any
    time: Any


@dataclass
class ParsedSegment:
    from_airport: ParsedAirport
    to_airport: ParsedAirport
    departure: ParsedDatetime
    arrival: ParsedDatetime
    duration: Any
    plane_type: Any = None
    airline_details: _SegmentAirlineDetails | None = None


@dataclass
class ParsedFlight:
    type: str
    price: int
    airlines: Any
    flights: list[ParsedSegment]


class ParsedResultList(list[ParsedFlight]):
    metadata: ParsedMetadata | None = None


class GoogleFlightsSourceError(RuntimeError):
    """A retryable Google Flights response or transport error."""


class _NoFlightsFound(Exception):
    """Google Flights explicitly reported no matching flights."""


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


def _time_from_tuple(value: Any) -> datetime_time | None:
    if not isinstance(value, (tuple, list)) or not value:
        return None
    try:
        hour = 0 if value[0] is None else int(value[0])
        minute_value = value[1] if len(value) > 1 else None
        minute = 0 if minute_value is None else int(minute_value)
        return datetime_time(hour, minute)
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


def build_query(
    criteria: SearchCriteria,
    departure_date: date,
    return_date: date,
    *,
    max_stops: int = 0,
) -> GoogleFlightsQuery:
    if max_stops not in (0, 1):
        raise ValueError("max_stops must be 0 (direct) or 1 (one stop).")
    # Airline restrictions are applied locally after parsing every Google
    # result (marketing OR operating carrier on any segment). Sending a
    # Google airline filter would hide operating-carrier matches because
    # Google's filter follows the marketing carrier.
    return GoogleFlightsQuery(
        legs=(
            FlightLegQuery(
                date=departure_date,
                from_airport=criteria.origin,
                to_airport=criteria.destination,
                max_stops=max_stops,
                airlines=(),
            ),
            FlightLegQuery(
                date=return_date,
                from_airport=criteria.destination,
                to_airport=criteria.origin,
                max_stops=max_stops,
                airlines=(),
            ),
        ),
        language="zh-TW",
        currency="TWD",
        seat=1,
        trip=1,
        passengers=(1,),
    )


def _extract_script_data(html: str) -> str:
    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    if script is None:
        raise GoogleFlightsSourceError(
            "Google Flights response has no result payload (possible challenge)."
        )
    text = script.text()
    if (
        "errorHasStatus: true" in text
        or '"errorHasStatus": true' in text
        or '"errorHasStatus":true' in text
    ):
        raise _NoFlightsFound("Google Flights reported no flights found.")
    if "data:" not in text:
        raise GoogleFlightsSourceError(
            "Google Flights result payload is missing its data block."
        )
    return text.split("data:", 1)[1].rsplit(",", 1)[0]


def _decode_html_payload(data: str) -> list[Any]:
    if data.rstrip().endswith("errorHasStatus: true"):
        raise _NoFlightsFound("Google Flights reported no flights found.")
    if "errorHasStatus" in data:
        stripped = data.strip()
        try:
            candidate = json.loads(stripped)
        except (TypeError, ValueError):
            if "errorHasStatus: true" in data:
                raise _NoFlightsFound(
                    "Google Flights reported no flights found."
                ) from None
            candidate = None
        if isinstance(candidate, dict) and candidate.get("errorHasStatus"):
            raise _NoFlightsFound("Google Flights reported no flights found.")
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as error:
        raise GoogleFlightsSourceError(
            "Google Flights result payload is malformed."
        ) from error
    if not isinstance(payload, list):
        raise GoogleFlightsSourceError(
            "Google Flights result payload has an unexpected shape."
        )
    return payload


def _parse_batch_frames(response_text: str) -> list[Any]:
    if not isinstance(response_text, str):
        raise GoogleFlightsSourceError("Google Flights RPC returned an empty response.")
    stripped = response_text.lstrip()
    if stripped.startswith(")]}'"):
        newline = stripped.find("\n")
        stripped = stripped[newline + 1 :] if newline != -1 else ""
    decoder = json.JSONDecoder()
    position = 0
    frames: list[Any] = []
    length = len(stripped)
    while position < length:
        while position < length and stripped[position].isspace():
            position += 1
        if position >= length:
            break
        if stripped[position].isdigit():
            newline = stripped.find("\n", position)
            if newline == -1:
                raise GoogleFlightsSourceError(
                    "Google Flights RPC response is malformed."
                )
            marker = stripped[position:newline].strip()
            if not marker.isdigit():
                raise GoogleFlightsSourceError(
                    "Google Flights RPC response is malformed."
                )
            position = newline + 1
            continue
        try:
            frame, position = decoder.raw_decode(stripped, position)
        except json.JSONDecodeError as error:
            raise GoogleFlightsSourceError(
                "Google Flights RPC response is malformed."
            ) from error
        frames.append(frame)
    if not frames:
        raise GoogleFlightsSourceError(
            "Google Flights RPC response is malformed."
        )
    return frames


def _parse_rpc_payloads(response_text: str) -> list[list[Any]]:
    frames = _parse_batch_frames(response_text)
    payloads: list[list[Any]] = []
    saw_result_entry = False
    for frame in frames:
        if not isinstance(frame, list):
            raise GoogleFlightsSourceError(
                "Google Flights RPC response has an unexpected frame."
            )
        for entry in frame:
            if not (isinstance(entry, list) and entry and entry[0] == "wrb.fr"):
                continue
            saw_result_entry = True
            payload_text = entry[2] if len(entry) > 2 else None
            if not isinstance(payload_text, str):
                raise GoogleFlightsSourceError(
                    "Google Flights RPC returned an error response."
                )
            if len(entry) > 5 and entry[5] is not None:
                try:
                    error_details = json.dumps(entry[5], ensure_ascii=False)
                except (TypeError, ValueError):
                    error_details = str(entry[5])
                if "ErrorResponse" in error_details:
                    raise GoogleFlightsSourceError(
                        "Google Flights RPC returned an error response."
                    )
            try:
                payload = json.loads(payload_text)
            except json.JSONDecodeError as error:
                raise GoogleFlightsSourceError(
                    "Google Flights RPC payload is malformed."
                ) from error
            if not isinstance(payload, list) or len(payload) < 4:
                raise GoogleFlightsSourceError(
                    "Google Flights RPC payload has an unexpected shape."
                )
            payloads.append(payload)
    if not saw_result_entry or not payloads:
        raise GoogleFlightsSourceError(
            "Google Flights RPC response has no results payload."
        )
    return payloads


def _collect_metadata_airlines(
    payload: list[Any], airlines: dict[str, str]
) -> None:
    if len(payload) <= 7:
        return
    metadata = payload[7]
    if not isinstance(metadata, list) or len(metadata) < 2:
        return
    groups = metadata[1]
    if not isinstance(groups, list):
        return
    for group in groups:
        if not isinstance(group, list):
            continue
        for entry in group:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            raw_code, raw_name = entry[0], entry[1]
            if not isinstance(raw_code, str) or not isinstance(raw_name, str):
                continue
            code = raw_code.strip().upper()
            name = raw_name.strip()
            if _AIRLINE_CODE.fullmatch(code) and name:
                airlines.setdefault(code, name)


def _payload_items(payload: list[Any]):
    for section_index in (2, 3):
        if len(payload) <= section_index:
            continue
        section = payload[section_index]
        if not isinstance(section, list) or not section:
            continue
        items = section[0]
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, list) or len(item) < 2:
                continue
            flight = item[0]
            if (
                not isinstance(flight, list)
                or len(flight) < 3
                or not isinstance(flight[0], str)
                or not isinstance(flight[2], list)
            ):
                continue
            yield item


def _item_price(item: list[Any]) -> int | None:
    raw_price = item[1] if len(item) > 1 else None
    if not isinstance(raw_price, list) or not raw_price:
        return None
    first = raw_price[0]
    if not isinstance(first, list) or len(first) < 2:
        return None
    price = first[1]
    if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
        return None
    return price


def _convert_raw_segment(raw_segment: Any) -> ParsedSegment | None:
    if not isinstance(raw_segment, list):
        return None
    from_code = raw_segment[3] if len(raw_segment) > 3 else None
    from_name = raw_segment[4] if len(raw_segment) > 4 else None
    to_name = raw_segment[5] if len(raw_segment) > 5 else None
    to_code = raw_segment[6] if len(raw_segment) > 6 else None
    if not isinstance(from_code, str) or not isinstance(to_code, str):
        return None
    return ParsedSegment(
        from_airport=ParsedAirport(
            code=from_code,
            name=from_name if isinstance(from_name, str) else "",
        ),
        to_airport=ParsedAirport(
            code=to_code,
            name=to_name if isinstance(to_name, str) else "",
        ),
        departure=ParsedDatetime(
            date=raw_segment[20] if len(raw_segment) > 20 else None,
            time=raw_segment[8] if len(raw_segment) > 8 else None,
        ),
        arrival=ParsedDatetime(
            date=raw_segment[21] if len(raw_segment) > 21 else None,
            time=raw_segment[10] if len(raw_segment) > 10 else None,
        ),
        duration=raw_segment[11] if len(raw_segment) > 11 else None,
        plane_type=raw_segment[17] if len(raw_segment) > 17 else None,
        airline_details=_parse_segment_airline_details(raw_segment),
    )


def _convert_raw_item(item: list[Any], price: int) -> ParsedFlight | None:
    flight = item[0]
    segments: list[ParsedSegment] = []
    for raw_segment in flight[2]:
        parsed_segment = _convert_raw_segment(raw_segment)
        if parsed_segment is None:
            return None
        segments.append(parsed_segment)
    if not segments:
        return None
    return ParsedFlight(
        type=flight[0],
        price=price,
        airlines=flight[1] if len(flight) > 1 else None,
        flights=segments,
    )


def parse_google_flights_page(page: GoogleFlightsPage) -> ParsedResultList:
    """Parse the search page and every shopping RPC batch into one result list.

    Google's initial HTML payload only holds a small subset of results; the
    shopping RPC batches carry the complete list (and load-more results).
    All payloads are merged, metadata is combined across frames, and any
    malformed/error RPC batch fails the whole parse so partial results are
    never presented as complete.
    """
    if not isinstance(page, GoogleFlightsPage):
        raise GoogleFlightsSourceError("Google Flights page payload is invalid.")
    html_payload = _decode_html_payload(_extract_script_data(page.html))
    payloads: list[list[Any]] = [html_payload]
    for response_text in page.rpc_responses:
        payloads.extend(_parse_rpc_payloads(response_text))

    metadata_airlines: dict[str, str] = {}
    for payload in payloads:
        _collect_metadata_airlines(payload, metadata_airlines)
    metadata = ParsedMetadata(
        airlines=[
            ParsedAirline(code=code, name=name)
            for code, name in metadata_airlines.items()
        ]
    )
    result = ParsedResultList()
    result.metadata = metadata
    for payload in payloads:
        for item in _payload_items(payload):
            price = _item_price(item)
            if price is None:
                continue
            parsed_flight = _convert_raw_item(item, price)
            if parsed_flight is not None:
                result.append(parsed_flight)
    return result


def _extract_session_params(html: str) -> tuple[str, str]:
    sid_match = re.search(r'"FdrFJe"\s*:\s*"(-?\d+)"', html)
    bl_match = re.search(r'"cfb2h"\s*:\s*"([^"]+)"', html)
    if sid_match is None or bl_match is None:
        raise GoogleFlightsSourceError(
            "Google Flights response is missing session parameters."
        )
    return sid_match.group(1), bl_match.group(1)


def _build_rpc_inner(query: GoogleFlightsQuery, *, more_flag: int = 1) -> list[Any]:
    legs: list[list[Any]] = []
    for leg in query.legs:
        max_stops = 0 if leg.max_stops is None else leg.max_stops
        legs.append(
            [
                [[[leg.from_airport, 0]]],
                [[[leg.to_airport, 0]]],
                None,
                max_stops + 1,
                None,
                None,
                leg.date.isoformat(),
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                3,
            ]
        )
    return [
        [],
        [
            None,
            None,
            1,
            None,
            [],
            1,
            [1, 0, 0, 0],
            None,
            None,
            None,
            None,
            None,
            None,
            legs,
            None,
            None,
            None,
            1,
        ],
        0,
        more_flag,
        0,
        1,
    ]


def _default_fetch_page(
    query: GoogleFlightsQuery, *, timeout_seconds: float = 30.0
) -> GoogleFlightsPage:
    deadline = time.monotonic() + max(0.1, timeout_seconds)

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Google Flights request timed out.")
        return max(0.1, min(20.0, left))

    client = primp.Client(
        impersonate="chrome_145",
        impersonate_os="macos",
        referer=True,
        timeout=max(0.1, min(20.0, timeout_seconds)),
    )
    response = client.get(
        GOOGLE_FLIGHTS_URL,
        params=query.params(),
        timeout=remaining(),
    )
    if response.status_code != 200:
        raise GoogleFlightsSourceError(
            f"Google Flights returned HTTP {response.status_code}."
        )
    html = response.text
    _ensure_usable_html(html)
    sid, bl = _extract_session_params(html)
    inner = _build_rpc_inner(query, more_flag=_RPC_MORE_FLAG)
    body = urllib.parse.urlencode(
        {
            "f.req": json.dumps(
                [None, json.dumps(inner, separators=(",", ":"))],
                separators=(",", ":"),
            )
        }
    )
    rpc_params = {
        "f.sid": sid,
        "bl": bl,
        "hl": query.language,
        "soc-app": "162",
        "soc-platform": "1",
        "soc-device": "1",
        "_reqid": str(random.randrange(1000, 9000) * 2),
        "rt": "c",
    }
    rpc_headers = {
        "content-type": "application/x-www-form-urlencoded;charset=utf-8",
        "x-same-domain": "1",
        "x-goog-ext-259736195-jspb": _RPC_JSPB_HEADER,
        "origin": "https://www.google.com",
        "referer": query.url(),
    }
    rpc_response = client.post(
        GOOGLE_FLIGHTS_RPC_URL,
        params=rpc_params,
        headers=rpc_headers,
        content=body.encode("utf-8"),
        timeout=remaining(),
    )
    if rpc_response.status_code != 200:
        raise GoogleFlightsSourceError(
            f"Google Flights RPC returned HTTP {rpc_response.status_code}."
        )
    return GoogleFlightsPage(html=html, rpc_responses=(rpc_response.text,))


def _ensure_usable_html(html: str) -> None:
    if not html:
        raise GoogleFlightsSourceError("Google Flights returned an empty response.")
    if "Verifying..." in html:
        raise GoogleFlightsSourceError("Google Flights served a verification page.")
    if "sgsync" in html:
        raise GoogleFlightsSourceError("Google Flights served an unusual traffic page.")
    if 'class="ds:1"' not in html:
        raise GoogleFlightsSourceError(
            "Google Flights response has no result payload (possible challenge)."
        )


class GoogleFlightsProvider:
    """Search one route using Google Flights' search page and results RPC."""

    def __init__(
        self,
        *,
        fetch_page: FetchPage | None = None,
        parse_page: ParsePage | None = None,
        request_interval_seconds: float = 1.5,
        retry_delay_seconds: float = 2.0,
        per_request_timeout_seconds: float = 30.0,
        max_attempts: int = 2,
        jitter_factor: Callable[[], float] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        self._request_interval_seconds = max(0.0, request_interval_seconds)
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)
        self._per_request_timeout_seconds = per_request_timeout_seconds
        self._max_attempts = max_attempts
        self._jitter_factor = jitter_factor or (
            lambda: random.uniform(2.0 / 3.0, 4.0 / 3.0)
        )
        self._fetch_page = fetch_page or (
            lambda query: _default_fetch_page(
                query, timeout_seconds=per_request_timeout_seconds
            )
        )
        self._parse_page = parse_page or parse_google_flights_page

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
            "Google Flights search %s->%s: 1 date, max_stops=%s, %s",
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
                page = await asyncio.wait_for(
                    asyncio.to_thread(self._fetch_page, query),
                    timeout=self._per_request_timeout_seconds,
                )
                _ensure_usable_html(page.html)
                try:
                    parsed = self._parse_page(page)
                except _NoFlightsFound:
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
                        "Google Flights attempt %s/%s failed for %s on %s: %s",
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

    def _parse_offers(
        self,
        parsed: Any,
        *,
        criteria: SearchCriteria,
        departure_date: date,
        return_date: date,
        query: GoogleFlightsQuery,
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
        seen: set[tuple[str, datetime_time, datetime_time, int, str]] = set()
        booking_url = query.url()
        for item in parsed:
            price = getattr(item, "price", None)
            if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
                continue
            # Only outbound segments and the total round-trip price are
            # exposed by Google's result payloads. The direct query rejects
            # multi-segment outbound itineraries; the return leg still relies
            # on Google honoring max_stops=0.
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
            if not isinstance(departure_time, datetime_time) or not isinstance(
                arrival_time, datetime_time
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
