"""Unit tests for the Google Flights provider adapter."""

from __future__ import annotations

import json
import time as time_module
import unittest
import urllib.parse
from datetime import date, time
from unittest.mock import patch

from tests.helpers import NOW
from travelbot.google_flights_provider import (
    GoogleFlightsPage,
    GoogleFlightsProvider,
    GoogleFlightsSourceError,
    ParsedAirline,
    ParsedAirport,
    ParsedDatetime,
    ParsedFlight,
    ParsedMetadata,
    ParsedResultList,
    ParsedSegment,
    _build_rpc_inner,
    _default_fetch_page,
    build_query,
    parse_google_flights_page,
)
from travelbot.google_flights_query import decode_query, decode_tfs
from travelbot.models import SearchCriteria

CRITERIA = SearchCriteria(
    origin="TPE",
    destination="FUK",
    date_start=date(2027, 2, 8),
    date_end=date(2027, 2, 13),
    airlines=("IT", "CI"),
)
UNRESTRICTED_CRITERIA = SearchCriteria(
    origin="TPE",
    destination="FUK",
    date_start=date(2027, 2, 8),
    date_end=date(2027, 2, 13),
)
FAKE_HTML = '<html><script class="ds:1"></script></html>'


def make_flights(
    *,
    code: str = "IT",
    name: str = "台灣虎航",
    price: int = 16780,
    departure_date: tuple[int, int, int] = (2027, 2, 8),
    departure_time: tuple[int | None, ...] = (8, 30),
    arrival_time: tuple[int | None, ...] = (12, 0),
    airlines: object = None,
    from_code: str = "TPE",
    to_code: str = "FUK",
) -> ParsedFlight:
    return ParsedFlight(
        type=code,
        price=price,
        airlines=airlines if airlines is not None else [name],
        flights=[
            ParsedSegment(
                from_airport=ParsedAirport(code=from_code, name=from_code),
                to_airport=ParsedAirport(code=to_code, name=to_code),
                departure=ParsedDatetime(
                    date=departure_date, time=departure_time
                ),
                arrival=ParsedDatetime(
                    date=departure_date, time=arrival_time
                ),
                duration=210,
                plane_type="A320",
            )
        ],
    )


def make_result_list(
    flights: list[ParsedFlight],
    *,
    airlines: list[tuple[str, str]] | None = None,
) -> ParsedResultList:
    result = ParsedResultList()
    metadata = airlines or [
        ("IT", "台灣虎航"),
        ("CI", "中華航空"),
        ("BR", "長榮航空"),
    ]
    result.metadata = ParsedMetadata(
        airlines=[ParsedAirline(code=code, name=name) for code, name in metadata],
    )
    result.extend(flights)
    return result


DEFAULT_METADATA_AIRLINES = (
    ("IT", "台灣虎航"),
    ("CI", "中華航空"),
    ("BR", "長榮航空"),
    ("NH", "全日空航空"),
    ("AF", "法國航空"),
    ("UA", "聯合航空"),
    ("CX", "國泰航空"),
    ("DE", "神鷹航空"),
)


def make_raw_segment(
    *,
    from_code: str = "TPE",
    to_code: str = "FUK",
    date_tuple: tuple[int, int, int] = (2027, 2, 8),
    departure_time: tuple[int, int] = (8, 30),
    arrival_time: tuple[int, int] = (12, 0),
    duration: int = 210,
    marketing: list[tuple[str, str | None]] | None = None,
    operating: tuple[str, str | None] | None = ("IT", "台灣虎航"),
) -> list[object]:
    segment: list[object] = [None] * 23
    segment[3] = from_code
    segment[4] = from_code
    segment[6] = to_code
    segment[5] = to_code
    segment[8] = list(departure_time)
    segment[10] = list(arrival_time)
    segment[11] = duration
    segment[17] = "A320"
    segment[20] = list(date_tuple)
    segment[21] = list(date_tuple)
    if marketing is not None:
        segment[15] = [
            [code, "0000", None, name] for code, name in marketing
        ]
    if operating is not None:
        segment[22] = [operating[0], "000", None, operating[1]]
    return segment


def make_raw_flight(
    segments: list[list[object]],
    *,
    type_code: str = "IT",
    airline_names: tuple[str, ...] = ("台灣虎航",),
) -> list[object]:
    flight: list[object] = [None] * 25
    flight[0] = type_code
    flight[1] = list(airline_names)
    flight[2] = segments
    flight[22] = [None] * 9
    flight[22][7] = 100
    flight[22][8] = 120
    return flight


def make_detailed_html(
    items: list[tuple[list[object], int]],
    *,
    metadata_airlines: tuple[tuple[str, str], ...] = DEFAULT_METADATA_AIRLINES,
) -> str:
    payload: list[object] = [None] * 8
    payload[3] = [[[flight, [[None, price]]] for flight, price in items]]
    payload[7] = [
        None,
        [[], [[code, name] for code, name in metadata_airlines]],
    ]
    return (
        '<html><body><script class="ds:1">data:'
        + json.dumps(payload, ensure_ascii=False)
        + ", x</script></body></html>"
    )


def make_detailed_provider(html: str) -> GoogleFlightsProvider:
    return GoogleFlightsProvider(
        fetch_page=lambda _: GoogleFlightsPage(html=html),
        request_interval_seconds=0,
        retry_delay_seconds=0,
    )


ERROR_FRAME = object()


def make_payload(
    *,
    payload2: list[tuple[list[object], int | None]] | None = None,
    payload3: list[tuple[list[object], int | None]] | None = None,
    metadata_airlines: tuple[tuple[str, str], ...] = (),
    include_alliance_group: bool = False,
) -> list[object]:
    payload: list[object] = [None] * 8

    def section(items: list[tuple[list[object], int | None]]) -> list[object]:
        return [
            [
                [flight, [[None, price]] if price is not None else []]
                for flight, price in items
            ],
            len(items),
            False,
            False,
            [1],
        ]

    if payload2 is not None:
        payload[2] = section(payload2)
    if payload3 is not None:
        payload[3] = section(payload3)
    groups: list[object] = []
    if include_alliance_group:
        groups.append([["ONEWORLD", "Oneworld"]])
    groups.append([[code, name] for code, name in metadata_airlines])
    payload[7] = [None, groups]
    return payload


def make_rpc_response(
    payloads: list[object],
    *,
    length_prefixes: bool = True,
    include_end: bool = True,
) -> str:
    frames: list[list[object]] = []
    for payload in payloads:
        if payload is ERROR_FRAME:
            frames.append(
                [
                    [
                        "wrb.fr",
                        None,
                        None,
                        None,
                        None,
                        [
                            13,
                            None,
                            [
                                [
                                    "type.googleapis.com/travel.frontend.flights.ErrorResponse",
                                    [],
                                ]
                            ],
                        ],
                    ]
                ]
            )
            continue
        payload_text = (
            payload
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False)
        )
        frames.append([["wrb.fr", None, payload_text, None, None, None]])
    if include_end:
        frames.append([["e", 4, None, None, 0]])
    pieces = [")]}'\n\n"]
    for frame in frames:
        line = json.dumps(frame, ensure_ascii=False)
        if length_prefixes:
            pieces.append(f"{len(line)}\n{line}\n")
        else:
            pieces.append(line + "\n")
    return "".join(pieces)


def make_payload_html(payload: object) -> str:
    return (
        '<html><body><script class="ds:1">data:'
        + json.dumps(payload, ensure_ascii=False)
        + ", x</script></body></html>"
    )


def make_no_results_html(
    metadata_airlines: tuple[tuple[str, str], ...] = DEFAULT_METADATA_AIRLINES,
) -> str:
    payload: list[object] = [None] * 8
    payload[3] = None
    payload[7] = [
        None,
        [[], [[code, name] for code, name in metadata_airlines]],
    ]
    return make_payload_html(payload)


class FakePrimpResponse:
    def __init__(self, status_code: int = 200, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class FakePrimpClient:
    def __init__(
        self,
        *,
        get_response: object,
        post_response: object = None,
    ) -> None:
        self.get_response = get_response
        self.post_response = post_response
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakePrimpResponse:
        self.calls.append(("GET", url, kwargs))
        if isinstance(self.get_response, Exception):
            raise self.get_response
        assert isinstance(self.get_response, FakePrimpResponse)
        return self.get_response

    def post(self, url: str, **kwargs: object) -> FakePrimpResponse:
        self.calls.append(("POST", url, kwargs))
        if isinstance(self.post_response, Exception):
            raise self.post_response
        assert isinstance(self.post_response, FakePrimpResponse)
        return self.post_response


LIVE_LIKE_HTML = (
    "<html><head><script>window.WIZ_global_data = "
    '{"FdrFJe":"-2246684446208165502","cfb2h":"bl_test"};</script>'
    '<script class="ds:1">data:[], x</script></head></html>'
)


class GoogleFlightsProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_build_query_has_two_legs_without_airline_filter(self) -> None:
        query = build_query(CRITERIA, date(2027, 2, 8), date(2027, 2, 13))
        info = decode_query(query)
        self.assertEqual(info.trip, 1)
        self.assertEqual(info.seat, 1)
        self.assertEqual(info.passengers, (1,))
        self.assertEqual(len(info.legs), 2)
        outbound, inbound = info.legs
        self.assertEqual(outbound.date, "2027-02-08")
        self.assertEqual(outbound.from_airport, "TPE")
        self.assertEqual(outbound.to_airport, "FUK")
        self.assertIsNotNone(outbound.max_stops)
        self.assertEqual(outbound.max_stops, 0)
        self.assertEqual(outbound.airlines, ())
        self.assertEqual(inbound.date, "2027-02-13")
        self.assertEqual(inbound.from_airport, "FUK")
        self.assertEqual(inbound.to_airport, "TPE")
        self.assertIsNotNone(inbound.max_stops)
        self.assertEqual(inbound.max_stops, 0)
        self.assertEqual(inbound.airlines, ())
        self.assertIn("hl=zh-TW", query.url())
        self.assertIn("curr=TWD", query.url())
        self.assertIn("tfs=", query.url())
        self.assertEqual(decode_tfs(query.params()["tfs"]), info)
        self.assertEqual(
            query.params()["tfs"],
            "GhwSCjIwMjctMDItMDgoAGoFEgNUUEVyBRIDRlVLGhwSCjIwMjctMDItMTMoAGoFEgNGVUtyBRIDVFBFQgEBSAGYAQE=",
        )

    def test_AC4_build_query_one_stop_applies_to_both_legs(self) -> None:
        query = build_query(
            CRITERIA, date(2027, 2, 8), date(2027, 2, 13), max_stops=1
        )
        info = decode_query(query)
        self.assertEqual(info.trip, 1)
        self.assertEqual(info.seat, 1)
        self.assertEqual(info.passengers, (1,))
        self.assertEqual(len(info.legs), 2)
        outbound, inbound = info.legs
        self.assertIsNotNone(outbound.max_stops)
        self.assertIsNotNone(inbound.max_stops)
        self.assertEqual(outbound.max_stops, 1)
        self.assertEqual(inbound.max_stops, 1)
        self.assertEqual(
            query.params()["tfs"],
            "GhwSCjIwMjctMDItMDgoAWoFEgNUUEVyBRIDRlVLGhwSCjIwMjctMDItMTMoAWoFEgNGVUtyBRIDVFBFQgEBSAGYAQE=",
        )
        with self.assertRaises(ValueError):
            build_query(
                CRITERIA, date(2027, 2, 8), date(2027, 2, 13), max_stops=2
            )

    def test_build_query_supports_dynamic_destination_and_return_date(self) -> None:
        plan = SearchCriteria(
            origin="TPE",
            destination="KIX",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 15),
            airlines=("CI", "BR"),
        )
        query = build_query(
            plan, date(2027, 2, 8), plan.date_end
        )
        info = decode_query(query)
        self.assertEqual(info.trip, 1)
        outbound, inbound = info.legs
        self.assertEqual(outbound.from_airport, "TPE")
        self.assertEqual(outbound.to_airport, "KIX")
        self.assertEqual(inbound.date, "2027-02-15")
        self.assertEqual(inbound.from_airport, "KIX")
        self.assertEqual(inbound.to_airport, "TPE")
        self.assertEqual(outbound.airlines, ())
        self.assertEqual(inbound.airlines, ())
        self.assertEqual(outbound.max_stops, 0)
        self.assertEqual(inbound.max_stops, 0)

    async def test_search_returns_filtered_offer_with_return_date(self) -> None:
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: make_result_list([make_flights()]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.return_date, date(2027, 2, 13))
        self.assertEqual(len(result.offers), 1)
        offer = result.offers[0]
        self.assertEqual(offer.airline, "台灣虎航")
        self.assertEqual(offer.airline_code, "IT")
        self.assertEqual(offer.total_price_twd, 16780)
        self.assertEqual(offer.return_date, date(2027, 2, 13))
        self.assertEqual(offer.source, "Google Flights")
        self.assertEqual(offer.stops, 0)
        self.assertTrue(offer.booking_url.startswith("https://www.google.com/"))
        self.assertEqual(offer.queried_at, NOW)

    async def test_time_tuples_with_omitted_zero_components(self) -> None:
        parsed = make_result_list(
            [
                make_flights(
                    departure_time=(None, 31),
                    arrival_time=(None, 55),
                )
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        offer = results[0].offers[0]
        self.assertEqual(offer.departure_time, time(0, 31))
        self.assertEqual(offer.arrival_time, time(0, 55))

    async def test_search_drops_non_allowlisted_and_unverifiable_airlines(self) -> None:
        parsed = make_result_list(
            [
                make_flights(code="IT", name="台灣虎航", price=16000),
                make_flights(code="BR", name="長榮航空", price=15000),
                make_flights(
                    code="IT",
                    name="台灣虎航",
                    price=14000,
                    airlines=["台灣虎航", "亞洲航空"],
                ),
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        offers = results[0].offers
        self.assertEqual([offer.airline_code for offer in offers], ["IT"])
        self.assertEqual(offers[0].total_price_twd, 16000)

    async def test_search_accepts_multi_airline_when_all_codes_allowed(self) -> None:
        parsed = make_result_list(
            [
                make_flights(
                    code="multi",
                    name="台灣虎航",
                    airlines=["台灣虎航", "中華航空"],
                )
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "IT")
        self.assertEqual(offer.airline, "台灣虎航")
        self.assertEqual(offer.stops, 0)

    async def test_search_accepts_multi_airline_when_any_code_allowed(
        self,
    ) -> None:
        parsed = make_result_list(
            [
                make_flights(
                    code="multi",
                    name="中華航空",
                    airlines=["中華航空", "長榮航空"],
                )
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        # CRITERIA allows IT and CI, not BR: CI matching is enough.
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "CI")
        self.assertEqual(offer.airline, "中華航空")
        self.assertEqual(offer.airline_tag, "")

    async def test_search_drops_multi_airline_when_name_cannot_be_mapped(
        self,
    ) -> None:
        parsed = make_result_list(
            [
                make_flights(
                    code="multi",
                    name="台灣虎航",
                    airlines=["台灣虎航", "未知航空"],
                )
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    async def test_search_accepts_ci_de_multi_airline_in_fallback(self) -> None:
        plan = SearchCriteria(
            origin="TPE",
            destination="FCO",
            date_start=date(2027, 7, 5),
            date_end=date(2027, 7, 15),
            airlines=("CI", "DE"),
        )
        parsed = make_result_list(
            [
                make_flights(
                    code="multi",
                    name="中華航空",
                    price=46854,
                    departure_date=(2027, 7, 5),
                    from_code="TPE",
                    to_code="FCO",
                    airlines=["中華航空", "神鷹航空"],
                )
            ],
            airlines=[("CI", "中華航空"), ("DE", "神鷹航空")],
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(plan, now=NOW, max_stops=1)
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "CI")
        self.assertEqual(offer.airline, "中華航空")
        self.assertEqual(offer.stops, 1)
        self.assertEqual(offer.total_price_twd, 46854)

    async def test_search_multi_airline_primary_code_uses_first_named_carrier(
        self,
    ) -> None:
        # CX sorts after AF, so sorting visible codes would pick AF; the
        # first listed carrier must win.
        plan = SearchCriteria(
            origin="TPE",
            destination="CDG",
            date_start=date(2027, 4, 8),
            date_end=date(2027, 4, 15),
            airlines=("CX", "AF"),
        )
        parsed = make_result_list(
            [
                make_flights(
                    code="multi",
                    name="國泰航空",
                    price=56820,
                    departure_date=(2027, 4, 8),
                    from_code="TPE",
                    to_code="CDG",
                    airlines=["國泰航空", "法國航空"],
                )
            ],
            airlines=[("CX", "國泰航空"), ("AF", "法國航空")],
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(plan, now=NOW, max_stops=1)
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "CX")
        self.assertEqual(offer.airline, "國泰航空")
        self.assertEqual(offer.stops, 1)

    async def test_search_multi_airline_edge_airline_lists(self) -> None:
        cases = (
            ("empty", [], "no_results"),
            ("non-list", "中華航空", "no_results"),
            ("duplicate-name", ["中華航空", "中華航空"], "ok"),
            ("single-verified-name", ["中華航空"], "ok"),
        )
        for label, airlines, expected_status in cases:
            with self.subTest(label=label):
                parsed = make_result_list(
                    [
                        make_flights(
                            code="multi",
                            name="中華航空",
                            airlines=airlines,  # type: ignore[arg-type]
                        )
                    ]
                )
                provider = GoogleFlightsProvider(
                    fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
                    parse_page=lambda _: parsed,
                    request_interval_seconds=0,
                    retry_delay_seconds=0,
                )
                results = await provider.search(CRITERIA, now=NOW)
                self.assertEqual(results[0].status, expected_status)
                if expected_status == "ok":
                    self.assertEqual(len(results[0].offers), 1)
                    self.assertEqual(results[0].offers[0].airline_code, "CI")
                    self.assertEqual(results[0].offers[0].stops, 0)

    async def test_search_deduplicates_identical_offers(self) -> None:
        parsed = make_result_list([make_flights(), make_flights()])
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(len(results[0].offers), 1)

    async def test_empty_or_missing_metadata_is_no_results(self) -> None:
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: ParsedResultList(),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    async def test_parser_error_retries_then_reports_error(self) -> None:
        calls = 0

        def parse(_: GoogleFlightsPage) -> ParsedResultList:
            nonlocal calls
            calls += 1
            raise TypeError("'NoneType' object is not subscriptable")

        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=parse,
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(calls, 2)

    async def test_challenge_page_retries_then_reports_error(self) -> None:
        calls = 0

        def fetch(_: object) -> GoogleFlightsPage:
            nonlocal calls
            calls += 1
            return GoogleFlightsPage(html="<html><title>Verifying...</title></html>")

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            parse_page=lambda _: self.fail("parse should not run"),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(calls, 2)

    async def test_transient_error_retries_and_succeeds(self) -> None:
        calls = 0

        def fetch(_: object) -> GoogleFlightsPage:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary network error")
            return GoogleFlightsPage(html=FAKE_HTML)

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            parse_page=lambda _: make_result_list([make_flights()]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(calls, 2)

    async def test_jitter_applies_to_retry_delay(self) -> None:
        calls = 0

        def fetch(_: object) -> GoogleFlightsPage:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary network error")
            return GoogleFlightsPage(html=FAKE_HTML)

        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            parse_page=lambda _: make_result_list([]),
            request_interval_seconds=1.5,
            retry_delay_seconds=2.0,
            max_attempts=2,
            jitter_factor=lambda: 2.0 / 3.0,
        )
        with patch(
            "travelbot.google_flights_provider.asyncio.sleep", side_effect=fake_sleep
        ):
            results = await provider.search(CRITERIA, now=NOW)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 2.0 * 2.0 / 3.0)

    async def test_zero_bases_skip_waiting_and_jitter_draws(self) -> None:
        draws = 0

        def factor() -> float:
            nonlocal draws
            draws += 1
            return 1.0

        async def fail_sleep(_: float) -> None:
            self.fail("sleep should not be called for zero bases")

        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: make_result_list([]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            jitter_factor=factor,
        )
        with patch(
            "travelbot.google_flights_provider.asyncio.sleep", side_effect=fail_sleep
        ):
            await provider.search(CRITERIA, now=NOW)
        self.assertEqual(draws, 0)

    def test_default_jitter_stays_within_expected_bounds(self) -> None:
        provider = GoogleFlightsProvider()
        self.assertEqual(provider._wait_seconds(0), 0.0)
        interval_values = [provider._wait_seconds(1.5) for _ in range(50)]
        retry_values = [provider._wait_seconds(2.0) for _ in range(50)]
        self.assertTrue(
            all(1.0 <= value <= 2.0 for value in interval_values), interval_values
        )
        self.assertTrue(
            all(
                4.0 / 3.0 <= value <= 8.0 / 3.0 for value in retry_values
            ),
            retry_values,
        )
        self.assertGreater(len(set(interval_values)), 1)

    async def test_one_stop_itinerary_is_accepted_with_total_duration(self) -> None:
        segments = [
            ParsedSegment(
                from_airport=ParsedAirport(code="TPE", name="TPE"),
                to_airport=ParsedAirport(code="ICN", name="ICN"),
                departure=ParsedDatetime(
                    date=(2027, 2, 8), time=(8, 0)
                ),
                arrival=ParsedDatetime(
                    date=(2027, 2, 8), time=(11, 35)
                ),
                duration=155,
                plane_type="A320",
            ),
            ParsedSegment(
                from_airport=ParsedAirport(code="ICN", name="ICN"),
                to_airport=ParsedAirport(code="FUK", name="FUK"),
                departure=ParsedDatetime(
                    date=(2027, 2, 8), time=(14, 0)
                ),
                arrival=ParsedDatetime(
                    date=(2027, 2, 8), time=(16, 30)
                ),
                duration=150,
                plane_type="A320",
            ),
        ]
        itinerary = ParsedFlight(
            type="LJ",
            price=12345,
            airlines=["Jin Air"],
            flights=segments,
        )
        parsed = make_result_list(
            [itinerary],
            airlines=[("LJ", "Jin Air"), ("IT", "台灣虎航"), ("CI", "中華航空")],
        )
        plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("LJ",),
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        direct = await provider.search(plan, now=NOW)
        self.assertEqual(direct[0].status, "no_results")
        results = await provider.search(plan, now=NOW, max_stops=1)
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "LJ")
        self.assertEqual(offer.stops, 1)
        self.assertEqual(offer.departure_time, time(8, 0))
        self.assertEqual(offer.arrival_time, time(16, 30))
        self.assertEqual(offer.duration_minutes, 155 + 145 + 150)

    async def test_two_stop_itinerary_is_dropped(self) -> None:
        segments = [
            ParsedSegment(
                from_airport=ParsedAirport(code="TPE", name="TPE"),
                to_airport=ParsedAirport(code="ICN", name="ICN"),
                departure=ParsedDatetime(date=(2027, 2, 8), time=(8, 0)),
                arrival=ParsedDatetime(date=(2027, 2, 8), time=(9, 0)),
                duration=60,
                plane_type="A320",
            ),
            ParsedSegment(
                from_airport=ParsedAirport(code="ICN", name="ICN"),
                to_airport=ParsedAirport(code="KIX", name="KIX"),
                departure=ParsedDatetime(date=(2027, 2, 8), time=(10, 0)),
                arrival=ParsedDatetime(date=(2027, 2, 8), time=(11, 0)),
                duration=60,
                plane_type="A320",
            ),
            ParsedSegment(
                from_airport=ParsedAirport(code="KIX", name="KIX"),
                to_airport=ParsedAirport(code="FUK", name="FUK"),
                departure=ParsedDatetime(date=(2027, 2, 8), time=(12, 0)),
                arrival=ParsedDatetime(date=(2027, 2, 8), time=(13, 0)),
                duration=60,
                plane_type="A320",
            ),
        ]
        itinerary = ParsedFlight(
            type="IT",
            price=12345,
            airlines=["台灣虎航"],
            flights=segments,
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: make_result_list([itinerary]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        for max_stops in (0, 1):
            with self.subTest(max_stops=max_stops):
                results = await provider.search(
                    CRITERIA, now=NOW, max_stops=max_stops
                )
                self.assertEqual(results[0].status, "no_results")

    async def test_AC4_one_stop_search_marks_direct_outbound_as_transfer(self) -> None:
        # Only the outbound segments are exposed; the return leg can
        # still be the one-stop leg, so anything found by the fallback query
        # is tagged stops=1 even when the outbound itinerary is a single leg.
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: make_result_list([make_flights()]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW, max_stops=1)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(results[0].offers[0].stops, 1)

    async def test_nonstop_airport_and_date_mismatches_are_skipped(self) -> None:
        parsed = make_result_list(
            [
                make_flights(from_code="TSA"),
                make_flights(to_code="NRT"),
                make_flights(departure_date=(2027, 2, 9)),
                make_flights(price=0),
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    async def test_AC1_build_query_unrestricted_omits_airline_filter(self) -> None:
        query = build_query(
            UNRESTRICTED_CRITERIA, date(2027, 2, 8), date(2027, 2, 13)
        )
        info = decode_query(query)
        self.assertEqual(len(info.legs), 2)
        for leg in info.legs:
            self.assertEqual(leg.airlines, ())
        # Restricted and unrestricted queries both omit the airline filter;
        # restrictions are applied locally after parsing.
        restricted = decode_query(
            build_query(CRITERIA, date(2027, 2, 8), date(2027, 2, 13))
        )
        for leg in restricted.legs:
            self.assertEqual(leg.airlines, ())

    async def test_AC2_unrestricted_accepts_any_airline_and_multi_carriers(
        self,
    ) -> None:
        parsed = make_result_list(
            [
                make_flights(code="ZZ", name="Zed Air", price=12000),
                make_flights(
                    code="multi",
                    name="中華航空",
                    price=13000,
                    airlines=["中華航空", "長榮航空"],
                ),
                make_flights(code="IT", name="未知航空", price=11000),
                make_flights(
                    code="multi",
                    name="神秘航空",
                    price=14000,
                    airlines=["神秘航空", "未知航空"],
                ),
                make_flights(
                    code="multi",
                    name="神秘航空",
                    price=15000,
                    airlines=["未知航空", "中華航空"],
                ),
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(UNRESTRICTED_CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        offers = results[0].offers
        self.assertEqual(
            [(offer.airline_code, offer.airline) for offer in offers],
            [
                ("IT", "台灣虎航"),
                ("ZZ", "Zed Air"),
                ("CI", "中華航空"),
                ("", "神秘航空"),
                ("CI", "中華航空"),
            ],
        )
        self.assertEqual(
            [offer.total_price_twd for offer in offers],
            [11000, 12000, 13000, 14000, 15000],
        )

    async def test_AC2_unrestricted_uses_metadata_name_for_unknown_code(
        self,
    ) -> None:
        parsed = make_result_list(
            [make_flights(code="ZZ", name="Zed Air", price=12000)],
            airlines=[("ZZ", "Zed Airways")],
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(UNRESTRICTED_CRITERIA, now=NOW)
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "ZZ")
        self.assertEqual(offer.airline, "Zed Airways")

    async def test_AC2_unrestricted_skips_itinerary_without_airline_identity(
        self,
    ) -> None:
        for airlines in ([], "中華航空"):
            with self.subTest(airlines=airlines):
                parsed = make_result_list(
                    [
                        make_flights(
                            code="multi",
                            name="中華航空",
                            airlines=airlines,  # type: ignore[arg-type]
                        )
                    ]
                )
                provider = GoogleFlightsProvider(
                    fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
                    parse_page=lambda _: parsed,
                    request_interval_seconds=0,
                    retry_delay_seconds=0,
                )
                results = await provider.search(
                    UNRESTRICTED_CRITERIA, now=NOW
                )
                self.assertEqual(results[0].status, "no_results")
        missing_metadata = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: ParsedResultList(),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await missing_metadata.search(UNRESTRICTED_CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    async def test_AC2_unrestricted_dedupes_empty_code_by_airline_name(
        self,
    ) -> None:
        parsed = make_result_list(
            [
                make_flights(
                    code="multi",
                    name="神秘航空",
                    price=14000,
                    airlines=["神秘航空", "未知航空"],
                ),
                make_flights(
                    code="multi",
                    name="神秘航空",
                    price=14000,
                    airlines=["神秘航空", "未知航空"],
                ),
                make_flights(
                    code="multi",
                    name="未知航空",
                    price=14000,
                    airlines=["未知航空"],
                ),
            ]
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(UNRESTRICTED_CRITERIA, now=NOW)
        offers = results[0].offers
        self.assertEqual(len(offers), 2)
        self.assertEqual(
            [offer.airline for offer in offers], ["未知航空", "神秘航空"]
        )
        self.assertTrue(all(offer.airline_code == "" for offer in offers))


    async def test_empty_detailed_payload_is_no_results(self) -> None:
        provider = make_detailed_provider(make_detailed_html([]))
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    def test_parse_preserves_marketing_and_operating_carriers(
        self,
    ) -> None:
        codeshare = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        plain = make_raw_flight([make_raw_segment()])
        parsed = parse_google_flights_page(
            GoogleFlightsPage(
                html=make_detailed_html([(codeshare, 52596), (plain, 16780)])
            )
        )
        self.assertEqual(len(parsed), 2)
        details = parsed[0].flights[0].airline_details
        self.assertIsNotNone(details)
        assert details is not None
        self.assertTrue(details.valid)
        self.assertEqual(
            [(carrier.code, carrier.name) for carrier in details.marketing],
            [("NH", "全日空航空")],
        )
        self.assertEqual(details.operating.code, "BR")
        self.assertEqual(details.operating.name, "長榮航空")
        plain_details = parsed[1].flights[0].airline_details
        self.assertIsNotNone(plain_details)
        assert plain_details is not None
        self.assertTrue(plain_details.valid)
        self.assertEqual(
            [(carrier.code, carrier.name) for carrier in plain_details.marketing],
            [("IT", "台灣虎航")],
        )
        self.assertEqual(plain_details.operating.code, "IT")

    async def test_AC2_AC3_restricted_search_matches_marketing_or_operating(
        self,
    ) -> None:
        html = make_detailed_html(
            [
                (
                    make_raw_flight(
                        [
                            make_raw_segment(
                                marketing=[("NH", "全日空航空")],
                                operating=("BR", "長榮航空"),
                            )
                        ],
                        type_code="BR",
                        airline_names=("長榮航空",),
                    ),
                    52596,
                )
            ]
        )
        provider = make_detailed_provider(html)

        accepted = await provider.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("NH",),
            ),
            now=NOW,
        )
        self.assertEqual(accepted[0].status, "ok")
        self.assertEqual(len(accepted[0].offers), 1)
        offer = accepted[0].offers[0]
        self.assertEqual(offer.airline_code, "NH")
        self.assertEqual(offer.airline, "全日空航空")
        self.assertEqual(offer.airline_tag, "承攬：長榮航空")
        self.assertEqual(offer.total_price_twd, 52596)
        self.assertEqual(offer.stops, 0)
        self.assertEqual(offer.departure_time, time(8, 30))
        self.assertEqual(offer.arrival_time, time(12, 0))
        self.assertEqual(offer.duration_minutes, 210)

        operator_only = await provider.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("BR",),
            ),
            now=NOW,
        )
        self.assertEqual(operator_only[0].status, "ok")
        operator_offer = operator_only[0].offers[0]
        self.assertEqual(operator_offer.airline_code, "NH")
        self.assertEqual(operator_offer.airline, "全日空航空")
        self.assertEqual(operator_offer.airline_tag, "承攬：長榮航空")

        unrelated = await provider.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("CI",),
            ),
            now=NOW,
        )
        self.assertEqual(unrelated[0].status, "no_results")

        both_selected = await provider.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("BR", "NH"),
            ),
            now=NOW,
        )
        self.assertEqual(both_selected[0].offers[0].airline_code, "NH")
        self.assertEqual(both_selected[0].offers[0].airline, "全日空航空")
        self.assertEqual(
            both_selected[0].offers[0].airline_tag, "承攬：長榮航空"
        )

    async def test_AC2_AC3_multi_segment_any_match_and_shared_tag(
        self,
    ) -> None:
        mixed = make_raw_flight(
            [
                make_raw_segment(
                    to_code="ICN",
                    departure_time=(8, 30),
                    arrival_time=(11, 30),
                    duration=180,
                    marketing=[("AF", "法國航空")],
                    operating=("CI", "中華航空"),
                ),
                make_raw_segment(
                    from_code="ICN",
                    departure_time=(14, 0),
                    arrival_time=(16, 0),
                    duration=120,
                    operating=("AF", "法國航空"),
                ),
            ],
            type_code="multi",
            airline_names=("中華航空", "法國航空"),
        )
        provider = make_detailed_provider(make_detailed_html([(mixed, 46851)]))
        af_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("AF",),
        )
        accepted = await provider.search(af_plan, now=NOW, max_stops=1)
        self.assertEqual(accepted[0].status, "ok")
        offer = accepted[0].offers[0]
        self.assertEqual(offer.airline_code, "AF")
        self.assertEqual(offer.airline, "法國航空")
        self.assertEqual(offer.airline_tag, "承攬：中華航空")
        self.assertEqual(offer.stops, 1)

        direct = await provider.search(af_plan, now=NOW, max_stops=0)
        self.assertEqual(direct[0].status, "no_results")

        operator_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("CI",),
        )
        accepted_operator = await provider.search(
            operator_plan, now=NOW, max_stops=1
        )
        self.assertEqual(accepted_operator[0].status, "ok")
        self.assertEqual(accepted_operator[0].offers[0].airline_code, "AF")
        self.assertEqual(
            accepted_operator[0].offers[0].airline_tag,
            "承攬：中華航空",
        )

        unrelated_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("IT",),
        )
        rejected = await provider.search(
            unrelated_plan, now=NOW, max_stops=1
        )
        self.assertEqual(rejected[0].status, "no_results")

        both_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("AF", "CI"),
        )
        accepted_both = await provider.search(
            both_plan, now=NOW, max_stops=1
        )
        self.assertEqual(
            accepted_both[0].offers[0].airline_tag,
            "承攬：中華航空",
        )

    async def test_AC2_AC3_multi_segment_any_segment_match_and_operator_dedupe(
        self,
    ) -> None:
        second_marketing_outside = make_raw_flight(
            [
                make_raw_segment(
                    to_code="ICN",
                    departure_time=(8, 30),
                    arrival_time=(11, 30),
                    duration=180,
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                ),
                make_raw_segment(
                    from_code="ICN",
                    departure_time=(14, 0),
                    arrival_time=(16, 0),
                    duration=120,
                    marketing=[("CX", "國泰航空")],
                    operating=("UA", "聯合航空"),
                ),
            ],
            type_code="multi",
            airline_names=("長榮航空", "聯合航空"),
        )
        provider = make_detailed_provider(
            make_detailed_html([(second_marketing_outside, 48000)])
        )
        only_first = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("NH",),
        )
        accepted_first = await provider.search(
            only_first, now=NOW, max_stops=1
        )
        self.assertEqual(accepted_first[0].status, "ok")
        offer = accepted_first[0].offers[0]
        self.assertEqual(offer.airline_code, "NH")
        self.assertEqual(offer.airline, "全日空航空")
        self.assertEqual(offer.airline_tag, "承攬：長榮航空、聯合航空")

        only_second = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("UA",),
        )
        accepted_second = await provider.search(
            only_second, now=NOW, max_stops=1
        )
        self.assertEqual(accepted_second[0].status, "ok")
        self.assertEqual(accepted_second[0].offers[0].airline_code, "NH")

        unmatched = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("IT",),
        )
        rejected = await provider.search(
            unmatched, now=NOW, max_stops=1
        )
        self.assertEqual(rejected[0].status, "no_results")

        both = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("CX", "NH"),
        )
        accepted = await provider.search(both, now=NOW, max_stops=1)
        offer = accepted[0].offers[0]
        self.assertEqual(offer.airline_code, "NH")
        self.assertEqual(offer.airline, "全日空航空")
        self.assertEqual(offer.airline_tag, "承攬：長榮航空、聯合航空")

        same_operator = make_raw_flight(
            [
                make_raw_segment(
                    to_code="ICN",
                    departure_time=(8, 30),
                    arrival_time=(11, 30),
                    duration=180,
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                ),
                make_raw_segment(
                    from_code="ICN",
                    departure_time=(14, 0),
                    arrival_time=(16, 0),
                    duration=120,
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                ),
            ],
            type_code="multi",
            airline_names=("長榮航空",),
        )
        deduped = make_detailed_provider(
            make_detailed_html([(same_operator, 49000)])
        )
        accepted_dedup = await deduped.search(
            only_first, now=NOW, max_stops=1
        )
        self.assertEqual(
            accepted_dedup[0].offers[0].airline, "全日空航空"
        )
        self.assertEqual(
            accepted_dedup[0].offers[0].airline_tag, "承攬：長榮航空"
        )

    async def test_AC5_marketing_and_operating_name_fallbacks(self) -> None:
        no_segment_names = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[("NH", None)],
                    operating=("BR", None),
                )
            ],
            type_code="BR",
            airline_names=(),
        )
        plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("NH",),
        )
        with_metadata = make_detailed_provider(
            make_detailed_html([(no_segment_names, 52000)])
        )
        offer = (
            await with_metadata.search(plan, now=NOW)
        )[0].offers[0]
        self.assertEqual(offer.airline_code, "NH")
        self.assertEqual(offer.airline, "全日空航空")
        self.assertEqual(offer.airline_tag, "承攬：長榮航空")

        without_metadata = make_detailed_provider(
            make_detailed_html(
                [(no_segment_names, 52000)], metadata_airlines=()
            )
        )
        offer_codes = (
            await without_metadata.search(plan, now=NOW)
        )[0].offers[0]
        self.assertEqual(offer_codes.airline_code, "NH")
        self.assertEqual(offer_codes.airline, "NH")
        self.assertEqual(offer_codes.airline_tag, "承攬：BR")

    async def test_AC4_AC5_same_segment_multiple_marketing_carriers(self) -> None:
        multiple = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[
                        ("NH", "全日空航空"),
                        ("BR", "長榮航空"),
                    ],
                    operating=("BR", "長榮航空"),
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        provider = make_detailed_provider(make_detailed_html([(multiple, 53000)]))
        both_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("NH", "BR"),
        )
        accepted = await provider.search(both_plan, now=NOW)
        self.assertEqual(accepted[0].status, "ok")
        offer = accepted[0].offers[0]
        self.assertEqual(offer.airline_code, "NH")
        self.assertEqual(offer.airline, "全日空航空")
        self.assertEqual(offer.airline_tag, "")

        partial_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("NH",),
        )
        accepted_partial = await provider.search(partial_plan, now=NOW)
        self.assertEqual(accepted_partial[0].status, "ok")
        self.assertEqual(accepted_partial[0].offers[0].airline_code, "NH")
        self.assertEqual(accepted_partial[0].offers[0].airline_tag, "")

        operator_plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("BR",),
        )
        accepted_operator = await provider.search(operator_plan, now=NOW)
        self.assertEqual(accepted_operator[0].status, "ok")
        self.assertEqual(accepted_operator[0].offers[0].airline_tag, "")

        malformed_segment = make_raw_segment(
            marketing=[("NH", "全日空航空")],
            operating=("BR", "長榮航空"),
        )
        malformed_segment[15] = [
            ["NH", "5850", None, "全日空航空"],
            ["X", "9999", None, "壞資料"],
        ]
        malformed = make_raw_flight(
            [malformed_segment], type_code="BR", airline_names=("長榮航空",)
        )
        broken_provider = make_detailed_provider(
            make_detailed_html([(malformed, 54000)])
        )
        self.assertEqual(
            (await broken_provider.search(both_plan, now=NOW))[0].status,
            "no_results",
        )

    async def test_AC4_AC5_malformed_operating_fails_closed_in_restricted_only(
        self,
    ) -> None:
        missing_operating = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[("NH", "全日空航空")],
                    operating=None,
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        provider = make_detailed_provider(
            make_detailed_html([(missing_operating, 55000)])
        )
        restricted = await provider.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("NH",),
            ),
            now=NOW,
        )
        self.assertEqual(restricted[0].status, "no_results")
        unrestricted = await provider.search(
            UNRESTRICTED_CRITERIA, now=NOW
        )
        self.assertEqual(unrestricted[0].status, "ok")
        self.assertEqual(
            unrestricted[0].offers[0].airline_code, "BR"
        )
        self.assertEqual(unrestricted[0].offers[0].airline, "長榮航空")
        self.assertEqual(unrestricted[0].offers[0].airline_tag, "")

    async def test_AC2_malformed_segment_fails_closed_even_if_another_matches(
        self,
    ) -> None:
        flight = make_raw_flight(
            [
                make_raw_segment(
                    to_code="ICN",
                    departure_time=(8, 30),
                    arrival_time=(11, 30),
                    duration=180,
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                ),
                make_raw_segment(
                    from_code="ICN",
                    departure_time=(14, 0),
                    arrival_time=(16, 0),
                    duration=120,
                    marketing=[("CX", "國泰航空")],
                    operating=None,
                ),
            ],
            type_code="multi",
            airline_names=("長榮航空",),
        )
        provider = make_detailed_provider(make_detailed_html([(flight, 51000)]))
        restricted = await provider.search(
            SearchCriteria(
                origin="TPE",
                destination="FUK",
                date_start=date(2027, 2, 8),
                date_end=date(2027, 2, 13),
                airlines=("NH",),
            ),
            now=NOW,
            max_stops=1,
        )
        self.assertEqual(restricted[0].status, "no_results")
        unrestricted = await provider.search(
            UNRESTRICTED_CRITERIA, now=NOW, max_stops=1
        )
        self.assertEqual(unrestricted[0].status, "ok")
        self.assertEqual(unrestricted[0].offers[0].airline_tag, "")

    async def test_AC5_shared_operator_dedupes_by_code_across_segments(self) -> None:
        first = make_raw_segment(
            to_code="ICN",
            departure_time=(8, 30),
            arrival_time=(11, 30),
            duration=180,
            marketing=[("NH", "全日空航空")],
            operating=("BR", "長榮航空"),
        )
        second = make_raw_segment(
            from_code="ICN",
            departure_time=(14, 0),
            arrival_time=(16, 0),
            duration=120,
            marketing=[("NH", "全日空航空")],
            operating=("BR", None),
        )
        flight = make_raw_flight(
            [first, second],
            type_code="multi",
            airline_names=("長榮航空",),
        )
        provider = make_detailed_provider(
            make_detailed_html(
                [(flight, 49000)],
                metadata_airlines=(("NH", "全日空航空"),),
            )
        )
        plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("NH",),
        )
        offers = (await provider.search(plan, now=NOW, max_stops=1))[0].offers
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].airline_code, "NH")
        self.assertEqual(offers[0].airline, "全日空航空")
        self.assertEqual(offers[0].airline_tag, "承攬：長榮航空")

    async def test_AC4_restricted_drop_logs_reason_for_allowlist_and_malformed(
        self,
    ) -> None:
        plain_br = make_raw_flight(
            [
                make_raw_segment(
                    marketing=None,
                    operating=("BR", "長榮航空"),
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        missing_operating = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[("NH", "全日空航空")],
                    operating=None,
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        provider = make_detailed_provider(
            make_detailed_html([(plain_br, 52000), (missing_operating, 53000)])
        )
        plan = SearchCriteria(
            origin="TPE",
            destination="FUK",
            date_start=date(2027, 2, 8),
            date_end=date(2027, 2, 13),
            airlines=("NH",),
        )
        with self.assertLogs(
            "travelbot.google_flights_provider", level="WARNING"
        ) as logs:
            results = await provider.search(plan, now=NOW)
        self.assertEqual(results[0].status, "no_results")
        joined = "\n".join(logs.output)
        self.assertIn("no marketing/operating carriers in allowlist ['NH']", joined)
        self.assertIn("unverifiable marketing/operating carrier data", joined)

    async def test_AC3_unrestricted_display_uses_marketing_name_and_shared_tag(
        self,
    ) -> None:
        html = make_detailed_html(
            [
                (
                    make_raw_flight(
                        [
                            make_raw_segment(
                                marketing=[("NH", "全日空航空")],
                                operating=("BR", "長榮航空"),
                            )
                        ],
                        type_code="BR",
                        airline_names=("長榮航空",),
                    ),
                    52596,
                )
            ]
        )
        provider = make_detailed_provider(html)
        results = await provider.search(
            UNRESTRICTED_CRITERIA, now=NOW
        )
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "NH")
        self.assertEqual(offer.airline, "全日空航空")
        self.assertEqual(offer.airline_tag, "承攬：長榮航空")

    async def test_AC3_dedupe_keeps_same_primary_time_price_with_different_tags(
        self,
    ) -> None:
        shared_flight = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        self_operated = make_raw_flight(
            [
                make_raw_segment(
                    marketing=[("NH", "全日空航空")],
                    operating=("NH", "全日空航空"),
                )
            ],
            type_code="NH",
            airline_names=("全日空航空",),
        )
        provider = make_detailed_provider(
            make_detailed_html(
                [(shared_flight, 52596), (self_operated, 52596)]
            )
        )
        results = await provider.search(UNRESTRICTED_CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(len(results[0].offers), 2)
        self.assertEqual(
            {offer.airline_tag for offer in results[0].offers},
            {"承攬：長榮航空", ""},
        )

    async def test_AC3_unrestricted_rejects_never_but_falls_back_on_partial_raw(
        self,
    ) -> None:
        partial = make_raw_flight(
            [
                make_raw_segment(
                    to_code="ICN",
                    departure_time=(8, 30),
                    arrival_time=(11, 30),
                    duration=180,
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                ),
                make_raw_segment(
                    from_code="ICN",
                    departure_time=(14, 0),
                    arrival_time=(16, 0),
                    duration=120,
                    marketing=[("NH", "全日空航空")],
                    operating=None,
                ),
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        provider = make_detailed_provider(make_detailed_html([(partial, 51500)]))
        results = await provider.search(
            UNRESTRICTED_CRITERIA, now=NOW, max_stops=1
        )
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "BR")
        self.assertEqual(offer.airline, "長榮航空")
        self.assertEqual(offer.airline_tag, "")



    async def test_AC1_AC3_rpc_results_extend_initial_html_results(self) -> None:
        plan = SearchCriteria(
            origin="TPE",
            destination="FCO",
            date_start=date(2027, 7, 5),
            date_end=date(2027, 7, 15),
            airlines=(),
        )
        initial = make_raw_flight(
            [
                make_raw_segment(
                    to_code="FCO",
                    date_tuple=(2027, 7, 5),
                    departure_time=(22, 55),
                    arrival_time=(16, 0),
                    duration=1385,
                    marketing=[("CI", "中華航空")],
                    operating=("CI", "中華航空"),
                )
            ],
            type_code="CI",
            airline_names=("中華航空",),
        )
        turkish = make_raw_flight(
            [
                make_raw_segment(
                    to_code="FCO",
                    date_tuple=(2027, 7, 5),
                    departure_time=(21, 15),
                    arrival_time=(8, 55),
                    duration=1060,
                    marketing=None,
                    operating=("TK", "土耳其航空"),
                )
            ],
            type_code="TK",
            airline_names=("土耳其航空",),
        )
        emirates = make_raw_flight(
            [
                make_raw_segment(
                    to_code="FCO",
                    date_tuple=(2027, 7, 5),
                    departure_time=(1, 30),
                    arrival_time=(13, 25),
                    duration=1075,
                    marketing=None,
                    operating=("EK", "阿聯酋航空"),
                )
            ],
            type_code="EK",
            airline_names=("阿聯酋航空",),
        )
        metadata = (
            ("CI", "中華航空"),
            ("TK", "土耳其航空"),
            ("EK", "阿聯酋航空"),
        )
        html = make_detailed_html([(initial, 46851)], metadata_airlines=metadata)
        payload = make_payload(
            payload2=[(turkish, 35593)],
            payload3=[(initial, 46851), (emirates, 38386)],
            metadata_airlines=metadata,
        )
        page = GoogleFlightsPage(
            html=html,
            rpc_responses=(make_rpc_response([payload]),),
        )
        captured = []

        def fetch(query):
            captured.append(query)
            return page

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(plan, now=NOW, max_stops=1)
        self.assertEqual(results[0].status, "ok")
        offers = results[0].offers
        self.assertEqual(
            [offer.total_price_twd for offer in offers],
            [35593, 38386, 46851],
        )
        self.assertEqual(
            [offer.airline_code for offer in offers], ["TK", "EK", "CI"]
        )
        self.assertTrue(all(offer.stops == 1 for offer in offers))
        self.assertTrue(all(offer.source == "Google Flights" for offer in offers))
        self.assertTrue(
            all(offer.booking_url == captured[0].url() for offer in offers)
        )

    async def test_AC5_parse_merges_all_frames_payloads_metadata_and_skips_empty_price(
        self,
    ) -> None:
        flight_it = make_raw_flight(
            [
                make_raw_segment(
                    departure_time=(8, 30),
                    arrival_time=(12, 0),
                    duration=210,
                    marketing=None,
                    operating=("IT", "台灣虎航"),
                )
            ],
            type_code="IT",
            airline_names=("台灣虎航",),
        )
        flight_codeshare = make_raw_flight(
            [
                make_raw_segment(
                    departure_time=(9, 0),
                    arrival_time=(13, 0),
                    duration=240,
                    marketing=[("NH", "全日空航空")],
                    operating=("BR", "長榮航空"),
                )
            ],
            type_code="BR",
            airline_names=("長榮航空",),
        )
        flight_unknown = make_raw_flight(
            [
                make_raw_segment(
                    departure_time=(10, 0),
                    arrival_time=(14, 0),
                    duration=240,
                    marketing=None,
                    operating=("ZZ", None),
                )
            ],
            type_code="ZZ",
            airline_names=("Zed Air",),
        )
        flight_extra = make_raw_flight(
            [
                make_raw_segment(
                    departure_time=(15, 0),
                    arrival_time=(19, 0),
                    duration=240,
                    marketing=None,
                    operating=("IT", "台灣虎航"),
                )
            ],
            type_code="IT",
            airline_names=("台灣虎航",),
        )
        flight_no_price = make_raw_flight(
            [
                make_raw_segment(
                    departure_time=(16, 0),
                    arrival_time=(20, 0),
                    duration=240,
                    marketing=None,
                    operating=("IT", "台灣虎航"),
                )
            ],
            type_code="IT",
            airline_names=("台灣虎航",),
        )
        html = make_detailed_html(
            [(flight_it, 16780)],
            metadata_airlines=(("IT", "台灣虎航"), ("CI", "中華航空")),
        )
        frame1 = make_payload(
            payload2=[(flight_it, 16780), (flight_codeshare, 52596)],
            payload3=[(flight_unknown, 12000)],
            metadata_airlines=(),
            include_alliance_group=True,
        )
        frame2 = make_payload(
            payload2=[(flight_extra, 15000)],
            payload3=[(flight_it, 16780), (flight_no_price, None)],
            metadata_airlines=(
                ("NH", "全日空航空"),
                ("BR", "長榮航空"),
                ("ZZ", "Zed Airways"),
                ("IT", "台灣虎航"),
            ),
        )
        page = GoogleFlightsPage(
            html=html,
            rpc_responses=(
                make_rpc_response([frame1, frame2], length_prefixes=True),
            ),
        )
        parsed = parse_google_flights_page(page)
        assert parsed.metadata is not None
        self.assertTrue(
            {"IT", "CI", "NH", "BR", "ZZ"}
            <= {airline.code for airline in parsed.metadata.airlines}
        )
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: page,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(UNRESTRICTED_CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        offers = results[0].offers
        self.assertEqual(
            [offer.total_price_twd for offer in offers],
            [12000, 15000, 16780, 52596],
        )
        self.assertEqual(
            [(offer.airline_code, offer.airline) for offer in offers],
            [
                ("ZZ", "Zed Airways"),
                ("IT", "台灣虎航"),
                ("IT", "台灣虎航"),
                ("NH", "全日空航空"),
            ],
        )
        self.assertEqual(offers[-1].airline_tag, "承攬：長榮航空")
        self.assertEqual(len(offers), 4)

        # The parser also accepts responses without XSSI/length prefixes.
        plain_page = GoogleFlightsPage(
            html=html,
            rpc_responses=(
                make_rpc_response([frame1], length_prefixes=False),
            ),
        )
        plain_parsed = parse_google_flights_page(plain_page)
        self.assertEqual(len(plain_parsed), 4)

    async def test_AC7_normal_no_result_rpc_is_no_results_without_retry(self) -> None:
        payload = make_payload(
            metadata_airlines=(("IT", "台灣虎航"),),
        )
        page = GoogleFlightsPage(
            html=make_no_results_html(),
            rpc_responses=(make_rpc_response([payload]),),
        )
        parsed = parse_google_flights_page(page)
        self.assertEqual(list(parsed), [])
        self.assertIsNotNone(parsed.metadata)
        calls = 0

        def fetch(_):
            nonlocal calls
            calls += 1
            return page

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")
        self.assertEqual(calls, 1)

    async def test_AC7_error_has_status_is_no_results_without_retry(self) -> None:
        html = (
            '<html><script class="ds:1">AF_initDataCallback('
            "{key: 'ds:1', data:null, errorHasStatus: true, sideChannel: {}})"
            ";</script></html>"
        )
        calls = 0

        def fetch(_):
            nonlocal calls
            calls += 1
            return GoogleFlightsPage(html=html)

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")
        self.assertEqual(calls, 1)

    async def test_AC7_AC8_rpc_error_response_fails_whole_search_and_retries(
        self,
    ) -> None:
        flight = make_raw_flight([make_raw_segment()])
        html = make_detailed_html(
            [(flight, 16780)], metadata_airlines=DEFAULT_METADATA_AIRLINES
        )
        good_payload = make_payload(
            payload3=[(flight, 16780)],
            metadata_airlines=DEFAULT_METADATA_AIRLINES,
        )
        bad_response = make_rpc_response([ERROR_FRAME])
        for label, rpc_responses in (
            ("error-only", (bad_response,)),
            (
                "good-then-error",
                (make_rpc_response([good_payload]), bad_response),
            ),
        ):
            with self.subTest(label=label):
                page = GoogleFlightsPage(
                    html=html,
                    rpc_responses=rpc_responses,
                )
                with self.assertRaises(GoogleFlightsSourceError):
                    parse_google_flights_page(page)
                calls = 0

                def fetch(_):
                    nonlocal calls
                    calls += 1
                    return page

                provider = GoogleFlightsProvider(
                    fetch_page=fetch,
                    request_interval_seconds=0,
                    retry_delay_seconds=0,
                    max_attempts=2,
                )
                results = await provider.search(CRITERIA, now=NOW)
                self.assertEqual(results[0].status, "error")
                self.assertEqual(results[0].offers, ())
                self.assertIn("error response", results[0].error_message or "")
                self.assertEqual(calls, 2)

    async def test_AC7_malformed_rpc_responses_are_errors_not_no_results(
        self,
    ) -> None:
        flight = make_raw_flight([make_raw_segment()])
        html = make_detailed_html(
            [(flight, 16780)], metadata_airlines=DEFAULT_METADATA_AIRLINES
        )
        bad_responses = (
            "",
            "not json at all",
            make_rpc_response([], include_end=False),
            make_rpc_response(["not-json"]),
            make_rpc_response([[]]),
        )
        for response_text in bad_responses:
            with self.subTest(response=response_text[:30]):
                with self.assertRaises(GoogleFlightsSourceError):
                    parse_google_flights_page(
                        GoogleFlightsPage(
                            html=html,
                            rpc_responses=(response_text,),
                        )
                    )

    async def test_AC7_timeout_returns_error(self) -> None:
        calls = 0

        def fetch(_):
            nonlocal calls
            calls += 1
            time_module.sleep(0.05)
            return GoogleFlightsPage(html=FAKE_HTML)

        provider = GoogleFlightsProvider(
            fetch_page=fetch,
            parse_page=lambda _: make_result_list([]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            per_request_timeout_seconds=0.01,
            max_attempts=1,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(calls, 1)

    def test_AC4_rpc_inner_uses_more_flag_one_and_stop_field(self) -> None:
        direct = build_query(
            CRITERIA, date(2027, 2, 8), date(2027, 2, 13), max_stops=0
        )
        inner = _build_rpc_inner(direct, more_flag=1)
        self.assertEqual(inner[3], 1)
        legs = inner[1][13]
        self.assertEqual(legs[0][3], 1)
        self.assertEqual(legs[1][3], 1)
        self.assertEqual(legs[0][6], "2027-02-08")
        self.assertEqual(legs[0][0], [[["TPE", 0]]])
        self.assertEqual(legs[0][1], [[["FUK", 0]]])
        self.assertEqual(legs[1][6], "2027-02-13")
        one_stop = build_query(
            CRITERIA, date(2027, 2, 8), date(2027, 2, 13), max_stops=1
        )
        inner_one = _build_rpc_inner(one_stop, more_flag=1)
        legs_one = inner_one[1][13]
        self.assertEqual(legs_one[0][3], 2)
        self.assertEqual(legs_one[1][3], 2)

    def test_default_fetch_page_get_and_rpc_request_contract(self) -> None:
        flight = make_raw_flight([make_raw_segment()])
        rpc_text = make_rpc_response(
            [
                make_payload(
                    payload3=[(flight, 16780)],
                    metadata_airlines=DEFAULT_METADATA_AIRLINES,
                )
            ]
        )
        client = FakePrimpClient(
            get_response=FakePrimpResponse(200, LIVE_LIKE_HTML),
            post_response=FakePrimpResponse(200, rpc_text),
        )
        plan = SearchCriteria(
            origin="TPE",
            destination="FCO",
            date_start=date(2027, 7, 5),
            date_end=date(2027, 7, 15),
            airlines=(),
        )
        query = build_query(
            plan, date(2027, 7, 5), date(2027, 7, 15), max_stops=1
        )
        with patch(
            "travelbot.google_flights_provider.primp.Client",
            return_value=client,
        ):
            page = _default_fetch_page(query, timeout_seconds=5.0)

        self.assertEqual(len(client.calls), 2)
        method, url, get_kwargs = client.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(
            url, "https://www.google.com/travel/flights"
        )
        self.assertEqual(get_kwargs["params"], query.params())
        self.assertIn("timeout", get_kwargs)

        method, url, post_kwargs = client.calls[1]
        self.assertEqual(method, "POST")
        self.assertEqual(
            url,
            "https://www.google.com/_/FlightsFrontendUi/data/"
            "travel.frontend.flights.FlightsFrontendService/GetShoppingResults",
        )
        params = post_kwargs["params"]
        self.assertEqual(params["f.sid"], "-2246684446208165502")
        self.assertEqual(params["bl"], "bl_test")
        self.assertEqual(params["hl"], "zh-TW")
        self.assertEqual(params["soc-app"], "162")
        self.assertEqual(params["soc-platform"], "1")
        self.assertEqual(params["soc-device"], "1")
        self.assertEqual(params["rt"], "c")
        self.assertTrue(str(params["_reqid"]).isdigit())
        headers = post_kwargs["headers"]
        self.assertEqual(
            headers["content-type"],
            "application/x-www-form-urlencoded;charset=utf-8",
        )
        self.assertEqual(headers["x-same-domain"], "1")
        self.assertEqual(
            headers["x-goog-ext-259736195-jspb"],
            '["zh-TW","TW","TWD",1,null,[-480],null,null,7,[]]',
        )
        self.assertEqual(headers["origin"], "https://www.google.com")
        self.assertEqual(headers["referer"], query.url())
        content = post_kwargs["content"]
        self.assertIsInstance(content, bytes)
        form = urllib.parse.parse_qs(content.decode("utf-8"))
        request_json = json.loads(form["f.req"][0])
        self.assertIsNone(request_json[0])
        inner = json.loads(request_json[1])
        self.assertEqual(inner[3], 1)
        legs = inner[1][13]
        self.assertEqual(legs[0][3], 2)
        self.assertEqual(legs[1][3], 2)
        self.assertEqual(page.html, LIVE_LIKE_HTML)
        self.assertEqual(page.rpc_responses, (rpc_text,))
        parsed = parse_google_flights_page(page)
        self.assertEqual(len(parsed), 1)

    def test_default_fetch_page_failure_modes(self) -> None:
        flight = make_raw_flight([make_raw_segment()])
        rpc_text = make_rpc_response(
            [
                make_payload(
                    payload3=[(flight, 16780)],
                    metadata_airlines=DEFAULT_METADATA_AIRLINES,
                )
            ]
        )
        query = build_query(
            CRITERIA, date(2027, 2, 8), date(2027, 2, 13),
            max_stops=0,
        )
        cases = (
            ("get-status", FakePrimpResponse(500, ""), None),
            ("empty-html", FakePrimpResponse(200, ""), None),
            (
                "verifying",
                FakePrimpResponse(200, "<html><title>Verifying...</title></html>"),
                None,
            ),
            (
                "sgsync",
                FakePrimpResponse(200, "<html>sgsync traffic check</html>"),
                None,
            ),
            (
                "no-ds1",
                FakePrimpResponse(200, "<html><title>Google Flights</title></html>"),
                None,
            ),
            (
                "missing-sid",
                FakePrimpResponse(
                    200,
                    '<html><script>{"cfb2h":"bl"};</script>'
                    '<script class="ds:1"></script></html>',
                ),
                None,
            ),
            (
                "missing-bl",
                FakePrimpResponse(
                    200,
                    '<html><script>{"FdrFJe":"123"};</script>'
                    '<script class="ds:1"></script></html>',
                ),
                None,
            ),
            (
                "post-status",
                FakePrimpResponse(200, LIVE_LIKE_HTML),
                FakePrimpResponse(500, ""),
            ),
        )
        for label, get_response, post_response in cases:
            with self.subTest(label=label):
                client = FakePrimpClient(
                    get_response=get_response,
                    post_response=post_response
                    or FakePrimpResponse(200, rpc_text),
                )
                with patch(
                    "travelbot.google_flights_provider.primp.Client",
                    return_value=client,
                ):
                    with self.assertRaises(GoogleFlightsSourceError):
                        _default_fetch_page(query, timeout_seconds=5.0)
                if label != "post-status":
                    self.assertTrue(
                        all(call[0] == "GET" for call in client.calls),
                        client.calls,
                    )
                else:
                    self.assertEqual(
                        [call[0] for call in client.calls], ["GET", "POST"]
                    )

    async def test_source_and_search_log_use_google_flights_name(self) -> None:
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: GoogleFlightsPage(html=FAKE_HTML),
            parse_page=lambda _: make_result_list([make_flights()]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        with self.assertLogs(
            "travelbot.google_flights_provider", level="INFO"
        ) as logs:
            results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].offers[0].source, "Google Flights")
        joined = "\n".join(logs.output)
        self.assertIn("Google Flights search", joined)
        self.assertNotIn("fast-flights", joined.lower())


if __name__ == "__main__":
    unittest.main()
