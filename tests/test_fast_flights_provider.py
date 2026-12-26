from __future__ import annotations

import unittest
from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fast_flights.model import (
    Airline,
    Airport,
    CarbonEmission,
    Flights,
    JsMetadata,
    SimpleDatetime,
    SingleFlight,
)
from fast_flights.parser import ResultList
from fast_flights.pb.flights_pb2 import Info, Passenger, Seat

from travelbot.fast_flights_provider import FastFlightsProvider, build_query
from travelbot.models import SearchCriteria

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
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
    airlines: list[str] | None = None,
    from_code: str = "TPE",
    to_code: str = "FUK",
) -> Flights:
    return Flights(
        type=code,
        price=price,
        airlines=airlines if airlines is not None else [name],
        flights=[
            SingleFlight(
                from_airport=Airport(code=from_code, name=from_code),
                to_airport=Airport(code=to_code, name=to_code),
                departure=SimpleDatetime(
                    date=departure_date, time=departure_time
                ),
                arrival=SimpleDatetime(
                    date=departure_date, time=arrival_time
                ),
                duration=210,
                plane_type="A320",
            )
        ],
        carbon=CarbonEmission(typical_on_route=100, emission=100),
    )


def make_result_list(
    flights: list[Flights],
    *,
    airlines: list[tuple[str, str]] | None = None,
) -> ResultList:
    result = ResultList()
    metadata = airlines or [
        ("IT", "台灣虎航"),
        ("CI", "中華航空"),
        ("BR", "長榮航空"),
    ]
    result.metadata = JsMetadata(
        alliances=[],
        airlines=[Airline(code=code, name=name) for code, name in metadata],
    )
    result.extend(flights)
    return result


class FastFlightsProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_build_query_has_two_legs_and_allowlist(self) -> None:
        query = build_query(CRITERIA, date(2027, 2, 8), date(2027, 2, 13))
        info = Info.FromString(query.to_bytes())
        self.assertEqual(info.trip, 1)
        self.assertEqual(info.seat, Seat.ECONOMY)
        self.assertEqual(list(info.passengers), [Passenger.ADULT])
        self.assertEqual(len(info.data), 2)
        outbound, inbound = info.data
        self.assertEqual(outbound.date, "2027-02-08")
        self.assertEqual(outbound.from_airport.airport, "TPE")
        self.assertEqual(outbound.to_airport.airport, "FUK")
        self.assertTrue(outbound.HasField("max_stops"))
        self.assertEqual(outbound.max_stops, 0)
        self.assertEqual(list(outbound.airlines), ["IT", "CI"])
        self.assertEqual(inbound.date, "2027-02-13")
        self.assertEqual(inbound.from_airport.airport, "FUK")
        self.assertEqual(inbound.to_airport.airport, "TPE")
        self.assertTrue(inbound.HasField("max_stops"))
        self.assertEqual(inbound.max_stops, 0)
        self.assertEqual(list(inbound.airlines), ["IT", "CI"])
        self.assertIn("hl=zh-TW", query.url())
        self.assertIn("curr=TWD", query.url())
        self.assertIn("tfs=", query.url())

    def test_AC4_build_query_one_stop_applies_to_both_legs(self) -> None:
        query = build_query(
            CRITERIA, date(2027, 2, 8), date(2027, 2, 13), max_stops=1
        )
        info = Info.FromString(query.to_bytes())
        outbound, inbound = info.data
        self.assertTrue(outbound.HasField("max_stops"))
        self.assertTrue(inbound.HasField("max_stops"))
        self.assertEqual(outbound.max_stops, 1)
        self.assertEqual(inbound.max_stops, 1)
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
        info = Info.FromString(query.to_bytes())
        self.assertEqual(info.trip, 1)
        outbound, inbound = info.data
        self.assertEqual(outbound.from_airport.airport, "TPE")
        self.assertEqual(outbound.to_airport.airport, "KIX")
        self.assertEqual(inbound.date, "2027-02-15")
        self.assertEqual(inbound.from_airport.airport, "KIX")
        self.assertEqual(inbound.to_airport.airport, "TPE")
        self.assertEqual(list(outbound.airlines), ["CI", "BR"])
        self.assertEqual(outbound.max_stops, 0)
        self.assertEqual(inbound.max_stops, 0)

    async def test_search_returns_filtered_offer_with_return_date(self) -> None:
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: make_result_list([make_flights()]),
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
        self.assertEqual(offer.source, "Google Flights（fast-flights）")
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        offer = results[0].offers[0]
        self.assertEqual(offer.airline_code, "IT")
        self.assertEqual(offer.airline, "台灣虎航")
        self.assertEqual(offer.stops, 0)

    async def test_search_drops_multi_airline_when_any_code_outside_allowlist(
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        # CRITERIA allows IT and CI, not BR.
        self.assertEqual(results[0].status, "no_results")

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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
                provider = FastFlightsProvider(
                    fetch_html=lambda _: FAKE_HTML,
                    parse_html=lambda _: parsed,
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(len(results[0].offers), 1)

    async def test_empty_or_missing_metadata_is_no_results(self) -> None:
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: ResultList(),
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    async def test_parser_type_error_is_no_results_without_retry(self) -> None:
        calls = 0

        def parse(_: str) -> ResultList:
            nonlocal calls
            calls += 1
            raise TypeError("'NoneType' object is not subscriptable")

        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=parse,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")
        self.assertEqual(calls, 1)

    async def test_challenge_page_retries_then_reports_error(self) -> None:
        calls = 0

        def fetch(_: object) -> str:
            nonlocal calls
            calls += 1
            return "<html><title>Verifying...</title></html>"

        provider = FastFlightsProvider(
            fetch_html=fetch,
            parse_html=lambda _: self.fail("parse should not run"),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(calls, 2)

    async def test_transient_error_retries_and_succeeds(self) -> None:
        calls = 0

        def fetch(_: object) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary network error")
            return FAKE_HTML

        provider = FastFlightsProvider(
            fetch_html=fetch,
            parse_html=lambda _: make_result_list([make_flights()]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(calls, 2)

    async def test_jitter_applies_to_retry_delay(self) -> None:
        calls = 0

        def fetch(_: object) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary network error")
            return FAKE_HTML

        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        provider = FastFlightsProvider(
            fetch_html=fetch,
            parse_html=lambda _: make_result_list([]),
            request_interval_seconds=1.5,
            retry_delay_seconds=2.0,
            max_attempts=2,
            jitter_factor=lambda: 2.0 / 3.0,
        )
        with patch(
            "travelbot.fast_flights_provider.asyncio.sleep", side_effect=fake_sleep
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

        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: make_result_list([]),
            request_interval_seconds=0,
            retry_delay_seconds=0,
            jitter_factor=factor,
        )
        with patch(
            "travelbot.fast_flights_provider.asyncio.sleep", side_effect=fail_sleep
        ):
            await provider.search(CRITERIA, now=NOW)
        self.assertEqual(draws, 0)

    def test_default_jitter_stays_within_expected_bounds(self) -> None:
        provider = FastFlightsProvider()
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
            SingleFlight(
                from_airport=Airport(code="TPE", name="TPE"),
                to_airport=Airport(code="ICN", name="ICN"),
                departure=SimpleDatetime(
                    date=(2027, 2, 8), time=(8, 0)
                ),
                arrival=SimpleDatetime(
                    date=(2027, 2, 8), time=(11, 35)
                ),
                duration=155,
                plane_type="A320",
            ),
            SingleFlight(
                from_airport=Airport(code="ICN", name="ICN"),
                to_airport=Airport(code="FUK", name="FUK"),
                departure=SimpleDatetime(
                    date=(2027, 2, 8), time=(14, 0)
                ),
                arrival=SimpleDatetime(
                    date=(2027, 2, 8), time=(16, 30)
                ),
                duration=150,
                plane_type="A320",
            ),
        ]
        itinerary = Flights(
            type="LJ",
            price=12345,
            airlines=["Jin Air"],
            flights=segments,
            carbon=CarbonEmission(typical_on_route=100, emission=100),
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
            SingleFlight(
                from_airport=Airport(code="TPE", name="TPE"),
                to_airport=Airport(code="ICN", name="ICN"),
                departure=SimpleDatetime(date=(2027, 2, 8), time=(8, 0)),
                arrival=SimpleDatetime(date=(2027, 2, 8), time=(9, 0)),
                duration=60,
                plane_type="A320",
            ),
            SingleFlight(
                from_airport=Airport(code="ICN", name="ICN"),
                to_airport=Airport(code="KIX", name="KIX"),
                departure=SimpleDatetime(date=(2027, 2, 8), time=(10, 0)),
                arrival=SimpleDatetime(date=(2027, 2, 8), time=(11, 0)),
                duration=60,
                plane_type="A320",
            ),
            SingleFlight(
                from_airport=Airport(code="KIX", name="KIX"),
                to_airport=Airport(code="FUK", name="FUK"),
                departure=SimpleDatetime(date=(2027, 2, 8), time=(12, 0)),
                arrival=SimpleDatetime(date=(2027, 2, 8), time=(13, 0)),
                duration=60,
                plane_type="A320",
            ),
        ]
        itinerary = Flights(
            type="IT",
            price=12345,
            airlines=["台灣虎航"],
            flights=segments,
            carbon=CarbonEmission(typical_on_route=100, emission=100),
        )
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: make_result_list([itinerary]),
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
        # fast-flights only exposes the outbound segments; the return leg can
        # still be the one-stop leg, so anything found by the fallback query
        # is tagged stops=1 even when the outbound itinerary is a single leg.
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: make_result_list([make_flights()]),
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
            request_interval_seconds=0,
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=NOW)
        self.assertEqual(results[0].status, "no_results")

    async def test_AC1_build_query_unrestricted_omits_airline_filter(self) -> None:
        query = build_query(
            UNRESTRICTED_CRITERIA, date(2027, 2, 8), date(2027, 2, 13)
        )
        info = Info.FromString(query.to_bytes())
        self.assertEqual(len(info.data), 2)
        for leg in info.data:
            self.assertEqual(list(leg.airlines), [])
            field_numbers = [field.number for field, _ in leg.ListFields()]
            self.assertNotIn(6, field_numbers)
        # The restricted query still carries the airline filter on both legs.
        restricted = Info.FromString(
            build_query(CRITERIA, date(2027, 2, 8), date(2027, 2, 13)).to_bytes()
        )
        for leg in restricted.data:
            self.assertEqual(list(leg.airlines), ["IT", "CI"])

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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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
                provider = FastFlightsProvider(
                    fetch_html=lambda _: FAKE_HTML,
                    parse_html=lambda _: parsed,
                    request_interval_seconds=0,
                    retry_delay_seconds=0,
                )
                results = await provider.search(
                    UNRESTRICTED_CRITERIA, now=NOW
                )
                self.assertEqual(results[0].status, "no_results")
        missing_metadata = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: ResultList(),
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
        provider = FastFlightsProvider(
            fetch_html=lambda _: FAKE_HTML,
            parse_html=lambda _: parsed,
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


if __name__ == "__main__":
    unittest.main()
