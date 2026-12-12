from __future__ import annotations

import asyncio
import gc
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx

from travelbot.models import DailyPriceBatch, DailyPricePoint, SearchRequest
from travelbot.provider import FlightProviderError
from travelbot.store import NotificationStore
from travelbot.tigerair import (
    DAILY_PRICES_SOURCE,
    HttpDailyPriceTransport,
    TigerairDailyPriceProvider,
    _SHARED_SEARCH_LOCKS,
    _shared_search_lock,
    build_booking_url,
    pair_daily_prices,
    parse_daily_prices,
)

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def request(
    destination_id: str = "japan",
    *,
    origins=("TPE",),
    destinations=("KIX",),
    start=date(2027, 1, 10),
    end=date(2027, 1, 11),
    days=5,
) -> SearchRequest:
    return SearchRequest(
        destination_id=destination_id,
        origins=origins,
        destinations=destinations,
        departure_start=start,
        departure_end=end,
        trip_days=days,
    )


def batch(origin: str, destination: str, since: date, until: date, amount=3000):
    prices = {}
    current = since
    while current <= until:
        prices[current] = DailyPricePoint(current, Decimal(amount), "TWD")
        current += timedelta(days=1)
    return DailyPriceBatch(origin, destination, prices, DAILY_PRICES_SOURCE, NOW)


class FakeTransport:
    def __init__(self) -> None:
        self.calls = []
        self.fail_routes = set()
        self.active = 0
        self.max_active = 0

    async def fetch(self, origin, destination, since, until):
        self.calls.append((origin, destination, since, until))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        if (origin, destination) in self.fail_routes:
            raise FlightProviderError("mock API failure")
        return batch(origin, destination, since, until)


class DailyPriceParserTests(unittest.TestCase):
    def test_parses_real_sample_and_ignores_unrelated_fields(self) -> None:
        payload = {
            "data": [
                {
                    "origin": "FUK",
                    "destination": "XX3",
                    "date": "2026-12-11",
                    "currency": "TWD",
                    "amount": 2899,
                    "amountDiff": None,
                    "fareLabels": [],
                },
                {
                    "origin": "FUK",
                    "destination": "XX3",
                    "date": "2026-12-12",
                    "currency": "TWD",
                    "amount": 0,
                    "fareLabels": ["SALE"],
                },
            ]
        }
        prices = parse_daily_prices(payload, origin="FUK", destination="XX3")
        self.assertEqual(list(prices), [date(2026, 12, 11)])
        self.assertEqual(prices[date(2026, 12, 11)].amount, Decimal(2899))

    def test_invalid_or_missing_price_entries_do_not_become_free(self) -> None:
        rows = []
        for index, amount in enumerate((0, -1, "2899", None, True, 1.5), start=11):
            rows.append(
                {
                    "origin": "TPE",
                    "destination": "KIX",
                    "date": f"2026-12-{index}",
                    "currency": "TWD",
                    "amount": amount,
                }
            )
        rows.append(
            {
                "origin": "TPE",
                "destination": "KIX",
                "date": "not-a-date",
                "currency": "TWD",
                "amount": 100,
            }
        )
        self.assertEqual(
            parse_daily_prices({"data": rows}, origin="TPE", destination="KIX"), {}
        )

    def test_bad_envelope_route_mismatch_and_conflicting_duplicates_fail_closed(self) -> None:
        with self.assertRaises(FlightProviderError):
            parse_daily_prices({}, origin="TPE", destination="KIX")
        with self.assertRaises(FlightProviderError):
            parse_daily_prices(
                {"data": [{"origin": "FUK", "destination": "XX3"}]},
                origin="TPE",
                destination="KIX",
            )
        rows = [
            {
                "origin": "TPE",
                "destination": "KIX",
                "date": "2026-12-11",
                "currency": "TWD",
                "amount": amount,
            }
            for amount in (1000, 2000)
        ]
        with self.assertRaises(FlightProviderError):
            parse_daily_prices({"data": rows}, origin="TPE", destination="KIX")

    def test_malformed_and_valid_duplicates_fail_closed_in_either_order(self) -> None:
        valid = {
            "origin": "TPE",
            "destination": "KIX",
            "date": "2027-01-10",
            "currency": "TWD",
            "amount": 3000,
        }
        for invalid_amount in (-1, "6299", None, True, 1.5):
            for malformed_first in (True, False):
                with self.subTest(amount=invalid_amount, malformed_first=malformed_first):
                    malformed = {**valid, "amount": invalid_amount}
                    rows = (
                        [malformed, valid]
                        if malformed_first
                        else [valid, malformed]
                    )
                    with self.assertRaises(FlightProviderError):
                        parse_daily_prices(
                            {"data": rows}, origin="TPE", destination="KIX"
                        )

    def test_booking_url_has_verified_round_trip_parameters(self) -> None:
        url = build_booking_url("TPE", "KIX", date(2027, 1, 15), date(2027, 1, 20))
        parsed = urlparse(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.hostname, "booking.tigerairtw.com")
        query = parse_qs(parsed.query)
        self.assertEqual(query["outbound"], ["TPE-KIX"])
        self.assertEqual(query["inbound"], ["KIX-TPE"])
        self.assertEqual(query["departureDate"], ["2027-01-15"])
        self.assertEqual(query["returnDate"], ["2027-01-20"])
        self.assertEqual(query["adult"], ["1"])
        self.assertEqual(query["type"], ["roundTrip"])
        self.assertEqual(query["currencyCode"], ["TWD"])


class TigerairProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = NotificationStore(Path(self.temp_dir.name) / "state.sqlite3")
        self.transport = FakeTransport()
        self.provider = TigerairDailyPriceProvider(self.store, self.transport)

    async def asyncTearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    async def test_five_routes_use_exactly_ten_requests_and_tsa_is_unsupported(self) -> None:
        destinations = ("NRT", "HND", "KIX", "FUK", "OKA")
        results = await self.provider.search(
            (request(origins=("TPE", "TSA"), destinations=destinations),),
            manual=False,
            now=NOW,
        )
        self.assertEqual(len(self.transport.calls), 10)
        self.assertEqual(len(results), 10)
        supported = [result for result in results if result.origin == "TPE"]
        self.assertTrue(all(result.status == "ok" for result in supported))
        self.assertTrue(all(len(result.offers) == 2 for result in supported))
        self.assertTrue(
            all(result.status == "unsupported" for result in results if result.origin == "TSA")
        )
        self.assertEqual(self.store.budget_usage(NOW.date()), (10, 0))

    async def test_requests_sharing_a_route_union_their_ranges_and_pair_their_own_trip_days(self) -> None:
        first = request("dest-a", start=date(2027, 1, 10), end=date(2027, 1, 12), days=3)
        second = request("dest-b", start=date(2027, 1, 20), end=date(2027, 1, 21), days=7)
        results = await self.provider.search((first, second), manual=False, now=NOW)
        self.assertEqual(len(self.transport.calls), 2)
        outbound_call, inbound_call = self.transport.calls
        self.assertEqual(outbound_call[2:], (date(2027, 1, 10), date(2027, 1, 21)))
        self.assertEqual(inbound_call[2:], (date(2027, 1, 13), date(2027, 1, 28)))
        by_destination = {result.destination_id: result for result in results}
        self.assertEqual(
            [offer.return_date for offer in by_destination["dest-a"].offers],
            [date(2027, 1, 13), date(2027, 1, 14), date(2027, 1, 15)],
        )
        self.assertEqual(
            [offer.return_date for offer in by_destination["dest-b"].offers],
            [date(2027, 1, 27), date(2027, 1, 28)],
        )

    async def test_pairing_never_mixes_dates_with_different_trip_lengths(self) -> None:
        req = request(start=date(2027, 1, 10), end=date(2027, 1, 10), days=5)
        outbound = batch("TPE", "KIX", date(2027, 1, 10), date(2027, 1, 10), amount=1000)
        inbound = batch("KIX", "TPE", date(2027, 1, 14), date(2027, 1, 16), amount=100)
        inbound.prices[date(2027, 1, 14)] = DailyPricePoint(
            date(2027, 1, 14), Decimal(1), "TWD"
        )
        offers = pair_daily_prices(
            req, origin="TPE", destination="KIX", outbound=outbound, inbound=inbound
        )
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].return_date, date(2027, 1, 15))
        self.assertEqual(offers[0].inbound_amount, Decimal(100))

    async def test_failure_is_counted_and_does_not_erase_other_routes(self) -> None:
        self.transport.fail_routes.add(("TPE", "NRT"))
        results = await self.provider.search(
            (request(destinations=("NRT", "KIX")),), manual=False, now=NOW
        )
        by_destination = {result.destination: result for result in results}
        self.assertEqual(by_destination["NRT"].status, "error")
        self.assertEqual(by_destination["KIX"].status, "ok")
        self.assertEqual(len(self.transport.calls), 3)
        self.assertEqual(self.store.budget_usage(NOW.date()), (3, 0))

    async def test_pairing_failure_is_isolated_to_its_request(self) -> None:
        original_pair = pair_daily_prices

        def pair_with_one_bad_request(request, **kwargs):
            if request.destination_id == "bad":
                raise ValueError("bad pair")
            return original_pair(request, **kwargs)

        with patch("travelbot.tigerair.pair_daily_prices", side_effect=pair_with_one_bad_request):
            results = await self.provider.search(
                (request("bad"), request("good")), manual=False, now=NOW
            )
        by_destination = {result.destination_id: result for result in results}
        self.assertEqual(by_destination["bad"].status, "error")
        self.assertEqual(by_destination["good"].status, "ok")
        self.assertEqual(len(self.transport.calls), 2)

    async def test_fourth_manual_query_is_stopped_before_io(self) -> None:
        for expected_manual in (1, 2, 3):
            results = await self.provider.search((request(),), manual=True, now=NOW)
            self.assertEqual(results[0].status, "ok")
            self.assertEqual(self.store.budget_usage(NOW.date())[1], expected_manual)
        calls_before = len(self.transport.calls)
        results = await self.provider.search((request(),), manual=True, now=NOW)
        self.assertEqual(results[0].status, "quota_exhausted")
        self.assertEqual(len(self.transport.calls), calls_before)
        self.assertEqual(self.store.budget_usage(NOW.date()), (6, 3))

    async def test_route_needing_two_requests_does_not_start_with_only_one_left(self) -> None:
        self.assertTrue(self.store.reserve_upstream_requests(NOW.date(), 39, NOW))
        results = await self.provider.search((request(),), manual=False, now=NOW)
        self.assertEqual(results[0].status, "quota_exhausted")
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.store.budget_usage(NOW.date()), (39, 0))

    async def test_budget_survives_provider_restart(self) -> None:
        await self.provider.search((request(),), manual=True, now=NOW)
        restarted = TigerairDailyPriceProvider(self.store, self.transport)
        await restarted.search((request(),), manual=True, now=NOW)
        await restarted.search((request(),), manual=True, now=NOW)
        result = await restarted.search((request(),), manual=True, now=NOW)
        self.assertEqual(result[0].status, "quota_exhausted")
        self.assertEqual(self.store.budget_usage(NOW.date()), (6, 3))

    async def test_concurrent_invocations_are_serial(self) -> None:
        first, second = await asyncio.gather(
            self.provider.search((request(),), manual=True, now=NOW),
            self.provider.search((request(),), manual=True, now=NOW),
        )
        self.assertEqual(first[0].status, "ok")
        self.assertEqual(second[0].status, "ok")
        self.assertEqual(self.transport.max_active, 1)
        self.assertEqual(self.store.budget_usage(NOW.date()), (4, 2))

    async def test_providers_with_independent_connections_are_serial(self) -> None:
        second_store = NotificationStore(self.store.path)
        second_provider = TigerairDailyPriceProvider(second_store, self.transport)
        try:
            first, second = await asyncio.gather(
                self.provider.search((request(),), manual=True, now=NOW),
                second_provider.search((request(),), manual=True, now=NOW),
            )
            self.assertEqual(first[0].status, "ok")
            self.assertEqual(second[0].status, "ok")
            self.assertEqual(self.transport.max_active, 1)
            self.assertEqual(self.store.budget_usage(NOW.date()), (4, 2))
        finally:
            second_store.close()

    async def test_only_unsupported_routes_use_zero_requests(self) -> None:
        results = await self.provider.search(
            (request(origins=("TSA",), destinations=("NRT", "PUS")),),
            manual=True,
            now=NOW,
        )
        self.assertTrue(all(result.status == "unsupported" for result in results))
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.store.budget_usage(NOW.date()), (0, 0))


class SharedLockLifecycleTests(unittest.TestCase):
    def test_shared_lock_table_does_not_retain_closed_event_loops(self) -> None:
        async def contend_for_shared_lock() -> None:
            lock = _shared_search_lock()
            await lock.acquire()
            waiter = asyncio.create_task(lock.acquire())
            await asyncio.sleep(0)
            lock.release()
            await waiter
            lock.release()

        gc.collect()
        baseline_entries = len(_SHARED_SEARCH_LOCKS)
        for _ in range(2):
            loop = asyncio.new_event_loop()
            loop.run_until_complete(contend_for_shared_lock())
            loop.close()
            loop = None
            gc.collect()
        self.assertEqual(len(_SHARED_SEARCH_LOCKS), baseline_entries)


class HttpTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_contract_and_parser(self) -> None:
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "origin": "TPE",
                            "destination": "KIX",
                            "date": "2027-01-15",
                            "currency": "TWD",
                            "amount": 6299,
                        }
                    ]
                },
            )

        transport = HttpDailyPriceTransport(
            transport=httpx.MockTransport(handler), clock=lambda: NOW
        )
        result = await transport.fetch(
            "TPE", "KIX", date(2027, 1, 15), date(2027, 1, 20)
        )
        self.assertEqual(result.prices[date(2027, 1, 15)].amount, Decimal(6299))
        params = requests[0].url.params
        self.assertEqual(params["origin"], "TPE")
        self.assertEqual(params["destination"], "KIX")
        self.assertEqual(params["since"], "2027-01-15")
        self.assertEqual(params["until"], "2027-01-20")
        self.assertEqual(params["userCurrency"], "TWD")
        self.assertEqual(params["pricingCurrency"], "TWD")
        await transport.close()


if __name__ == "__main__":
    unittest.main()
