from __future__ import annotations

import copy
import json
import time
import unittest
from datetime import date, datetime, time as datetime_time
from pathlib import Path
from zoneinfo import ZoneInfo

from tests.helpers import NOW, make_criteria
from travelbot.models import SearchCriteria
from travelbot.skyscanner_provider import (
    SKYSCANNER_BASE_URL,
    SkyscannerPage,
    SkyscannerProvider,
    SkyscannerQuery,
    SkyscannerSourceError,
    build_query,
    parse_skyscanner_offers,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "skyscanner_search.json"
CRITERIA = SearchCriteria(
    origin="TPE",
    destination="FUK",
    date_start=date(2026, 12, 30),
    date_end=date(2027, 1, 6),
)
QUERIED_AT = datetime(2026, 12, 29, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def parse(payload: dict, *, criteria: SearchCriteria = CRITERIA, max_stops=None):
    return parse_skyscanner_offers(
        payload,
        criteria=criteria,
        departure_date=criteria.date_start,
        return_date=criteria.date_end,
        queried_at=QUERIED_AT,
        max_stops=max_stops,
    )


class SkyscannerQueryTests(unittest.TestCase):
    def test_AC1_query_url_and_create_body_are_fixed_round_trip_request(self) -> None:
        query = build_query(CRITERIA, CRITERIA.date_start, CRITERIA.date_end)
        self.assertEqual(
            query.url(),
            "https://www.skyscanner.com.tw/transport/flights/tpe/fuk/"
            "261230/270106/?adults=1&currency=TWD&locale=zh-TW",
        )
        body = query.create_body("128667054", "128667957")
        self.assertEqual(body["cabinClass"], "ECONOMY")
        self.assertEqual(body["adults"], 1)
        self.assertEqual(body["childAges"], [])
        self.assertEqual(len(body["legs"]), 2)
        first, second = body["legs"]
        self.assertEqual(
            first["legOrigin"], {"@type": "entity", "entityId": "128667054"}
        )
        self.assertEqual(
            first["legDestination"],
            {"@type": "entity", "entityId": "128667957"},
        )
        self.assertEqual(
            first["dates"],
            {"@type": "date", "year": "2026", "month": "12", "day": "30"},
        )
        self.assertEqual(
            second["dates"],
            {"@type": "date", "year": "2027", "month": "1", "day": "6"},
        )
        self.assertEqual(SkyscannerQuery("TPE", "FUK", date(2026, 12, 30), date(2027, 1, 6)).url(), query.url())
        self.assertTrue(query.url().startswith(SKYSCANNER_BASE_URL))


class SkyscannerParserTests(unittest.TestCase):
    def test_AC1_fixture_maps_offers_codeshare_price_ceil_and_dedupe(self) -> None:
        offers = parse(load_fixture())
        self.assertEqual(
            [offer.total_price_twd for offer in offers],
            [7213, 7750, 11925, 12796, 14358],
        )
        self.assertTrue(all(offer.source == "Skyscanner" for offer in offers))
        self.assertTrue(
            all(
                offer.booking_url
                == "https://www.skyscanner.com.tw/transport/flights/tpe/fuk/"
                "261230/270106/?adults=1&currency=TWD&locale=zh-TW"
                for offer in offers
            )
        )
        cheapest = offers[0]
        self.assertEqual(cheapest.airline, "亞洲航空")
        self.assertEqual(cheapest.airline_code, "AK")
        self.assertEqual(cheapest.airline_tag, "")
        self.assertEqual(cheapest.departure_time, datetime_time(12, 0))
        self.assertEqual(cheapest.arrival_time, datetime_time(15, 20))
        self.assertEqual(cheapest.duration_minutes, 140)
        self.assertEqual(cheapest.return_departure_time, datetime_time(10, 55))
        self.assertEqual(cheapest.return_arrival_time, datetime_time(12, 40))
        self.assertEqual(cheapest.return_duration_minutes, 165)
        self.assertEqual(cheapest.stops, 0)
        self.assertEqual(cheapest.origin, "TPE")
        self.assertEqual(cheapest.destination, "FUK")
        self.assertEqual(cheapest.departure_date, date(2026, 12, 30))
        self.assertEqual(cheapest.return_date, date(2027, 1, 6))
        self.assertEqual(cheapest.queried_at, QUERIED_AT)

        transfer = next(offer for offer in offers if offer.stops == 1)
        self.assertEqual(transfer.airline, "日本越洋航空")
        self.assertEqual(transfer.departure_time, datetime_time(19, 40))
        self.assertEqual(transfer.arrival_time, datetime_time(8, 50))
        self.assertEqual(transfer.duration_minutes, 730)
        self.assertEqual(transfer.total_price_twd, 11925)
        self.assertIsNotNone(transfer.return_departure_time)
        self.assertIsNotNone(transfer.return_arrival_time)
        self.assertIsNotNone(transfer.return_duration_minutes)

        codeshare = next(offer for offer in offers if offer.airline_code == "TG")
        self.assertEqual(codeshare.airline, "泰國國際航空")
        self.assertEqual(codeshare.airline_tag, "承攬：長榮航空")
        self.assertEqual(codeshare.total_price_twd, 12796)

        # Two itineraries share the same outbound/price but differ only in
        # return details; the display contract dedupes to one row and keeps
        # the first item's return times.
        same_price = next(
            offer for offer in offers if offer.total_price_twd == 14358
        )
        self.assertEqual(
            sum(1 for offer in offers if offer.total_price_twd == 14358), 1
        )
        self.assertEqual(
            same_price.return_departure_time, datetime_time(20, 55)
        )
        self.assertEqual(same_price.return_arrival_time, datetime_time(22, 40))
        self.assertEqual(same_price.return_duration_minutes, 165)

    def test_AC1_max_stops_checks_both_outbound_and_return(self) -> None:
        payload = load_fixture()
        direct_only = parse(payload, max_stops=0)
        self.assertFalse(any(offer.stops > 0 for offer in direct_only))
        self.assertEqual(len(direct_only), 4)
        self.assertEqual(len(parse(payload, max_stops=1)), 5)

        # Return leg also respects max_stops even when outbound is direct.
        item = copy.deepcopy(payload["itineraries"]["results"][0])
        item["legs"][1]["stopCount"] = 1
        # Add a valid second segment to the return leg.
        ret = item["legs"][1]
        second = copy.deepcopy(ret["segments"][0])
        second["origin"] = {"displayCode": "NRT"}
        second["destination"] = {"displayCode": "TPE"}
        second["departure"] = "2027-01-06T15:00:00"
        second["arrival"] = "2027-01-06T18:00:00"
        ret["segments"][0]["destination"] = {"displayCode": "NRT"}
        ret["segments"][0]["arrival"] = "2027-01-06T14:00:00"
        ret["segments"].append(second)
        ret["arrival"] = "2027-01-06T18:00:00"
        synthetic = {
            "context": {"status": "complete"},
            "itineraries": {"results": [item]},
        }
        self.assertEqual(parse(synthetic, max_stops=0), ())
        self.assertEqual(len(parse(synthetic, max_stops=1)), 1)

    def test_AC1_airline_filter_uses_outbound_marketing_and_operating_codes(self) -> None:
        payload = load_fixture()
        br_only = parse(payload, criteria=SearchCriteria(
            origin="TPE", destination="FUK",
            date_start=date(2026, 12, 30), date_end=date(2027, 1, 6),
            airlines=("BR",),
        ))
        self.assertEqual(
            [(offer.airline_code, offer.total_price_twd) for offer in br_only],
            [("TG", 12796), ("BR", 14358)],
        )
        tg_only = parse(payload, criteria=SearchCriteria(
            origin="TPE", destination="FUK",
            date_start=date(2026, 12, 30), date_end=date(2027, 1, 6),
            airlines=("TG",),
        ))
        self.assertEqual([offer.total_price_twd for offer in tg_only], [12796])
        self.assertEqual(
            parse(payload, criteria=SearchCriteria(
                origin="TPE", destination="FUK",
                date_start=date(2026, 12, 30), date_end=date(2027, 1, 6),
                airlines=("ZZ",),
            )),
            (),
        )

        # Return-only carrier must not satisfy the outbound allowlist (Google parity).
        item = copy.deepcopy(payload["itineraries"]["results"][0])
        for segment in item["legs"][1]["segments"]:
            segment["marketingCarrier"] = {
                "displayCode": "BR", "name": "長榮航空"
            }
            segment["operatingCarrier"] = {
                "displayCode": "BR", "name": "長榮航空"
            }
        synthetic = {"context": {"status": "complete"}, "itineraries": {"results": [item]}}
        only_br = SearchCriteria(
            origin="TPE", destination="FUK",
            date_start=date(2026, 12, 30), date_end=date(2027, 1, 6),
            airlines=("BR",),
        )
        self.assertEqual(parse(synthetic, criteria=only_br), ())

    def test_AC1_skips_invalid_items_and_currency_rules(self) -> None:
        base = load_fixture()["itineraries"]["results"][0]

        def with_item(item: dict):
            return {"context": {"status": "complete"}, "itineraries": {"results": [item]}}

        self.assertEqual(len(parse(with_item(copy.deepcopy(base)))), 1)

        for mutation in (
            lambda i: i.update(isSelfTransfer=True),
            lambda i: i["price"].update(raw=0),
            lambda i: i["price"].update(raw=-1),
            lambda i: i["price"].update(raw=True),
            lambda i: i["price"].update(raw="7213"),
            lambda i: i["price"].update(raw=float("nan")),
            lambda i: i["price"].update(raw=float("inf")),
            lambda i: i.update(price={"formatted": "NT$1"}),
            lambda i: i["price"].update(currencyCode="USD"),
            lambda i: i["price"].update(currencyCode=None),
            lambda i: i.update(currency=None),
            lambda i: i["legs"][0].update(departure="2026-12-31T12:00:00"),
            lambda i: i["legs"][1].update(departure="2027-01-07T10:55:00"),
            lambda i: i["legs"][0]["origin"].update(displayCode="KIX"),
            lambda i: i["legs"][0]["segments"][0]["origin"].update(displayCode="KIX"),
            lambda i: i["legs"][0].update(stopCount=1),
            lambda i: i["legs"][0].update(stopCount=True),
            lambda i: i["legs"][0].update(durationInMinutes=0),
            lambda i: i["legs"][0].update(durationInMinutes=True),
            lambda i: i["legs"][0].update(segments=[]),
            lambda i: i["legs"][0].update(departure="not-a-date"),
            lambda i: i["legs"][0]["segments"][0].update(arrival="2026-12-30T11:00:00"),
            lambda i: i["legs"][0]["segments"][0].update(marketingCarrier=None),
            lambda i: i["legs"][0]["segments"][0].update(marketingCarrier={"displayCode": "!"}),
            lambda i: i["legs"][0]["segments"][0].update(operatingCarrier={"displayCode": "!"}),
            lambda i: (
                i["legs"][0]["origin"].pop("displayCode", None),
                i["legs"][0]["origin"].pop("id", None),
                i["legs"][0]["origin"].update(flightPlaceId="TPE"),
            ),
        ):
            item = copy.deepcopy(base)
            mutation(item)
            self.assertEqual(parse(with_item(item)), (), mutation)

        # Optional TWD currency and missing operating carrier are accepted.
        accepted = copy.deepcopy(base)
        accepted["price"]["currencyCode"] = " twd "
        accepted["legs"][0]["segments"][0]["operatingCarrier"] = None
        offers = parse(with_item(accepted))
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].airline_tag, "")
        # Name fallback to code and operating name fallback to operating code.
        fallback = copy.deepcopy(base)
        fallback["legs"][0]["segments"][0]["marketingCarrier"].pop("name")
        fallback["legs"][0]["segments"][0]["operatingCarrier"] = {
            "displayCode": "BR"
        }
        offers = parse(with_item(fallback))
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].airline, "AK")
        self.assertEqual(offers[0].airline_tag, "承攬：BR")

    def test_AC8_malformed_top_level_raises_and_empty_results_is_no_results(self) -> None:
        for bad in (
            None,
            [],
            {"context": {"status": "incomplete"}, "itineraries": {"results": []}},
            {"context": {"status": "complete"}},
            {"context": {"status": "complete"}, "itineraries": {}},
            {"context": {"status": "complete"}, "itineraries": {"results": None}},
        ):
            with self.assertRaises(SkyscannerSourceError):
                parse(bad)
        self.assertEqual(
            parse({"context": {"status": "complete"}, "itineraries": {"results": []}}),
            (),
        )


class SkyscannerProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_AC1_provider_returns_ok_and_no_results(self) -> None:
        calls = []
        provider = SkyscannerProvider(
            fetch_page=lambda query: (calls.append(query), SkyscannerPage(payload=load_fixture()))[1],
            retry_delay_seconds=0,
        )
        results = await provider.search(CRITERIA, now=QUERIED_AT, max_stops=0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(len(results[0].offers), 4)
        self.assertEqual(len(calls), 1)
        self.assertTrue(provider.configured)

        empty_provider = SkyscannerProvider(
            fetch_page=lambda query: SkyscannerPage(
                payload={"context": {"status": "complete"}, "itineraries": {"results": []}}
            ),
            retry_delay_seconds=0,
        )
        empty = await empty_provider.search(CRITERIA, now=QUERIED_AT)
        self.assertEqual(empty[0].status, "no_results")
        self.assertEqual(empty[0].offers, ())

    async def test_AC8_provider_retries_errors_and_respects_attempts(self) -> None:
        calls = []

        def flaky(query):
            calls.append(query)
            if len(calls) == 1:
                raise SkyscannerSourceError("temporary error")
            return SkyscannerPage(payload=load_fixture())

        provider = SkyscannerProvider(
            fetch_page=flaky,
            retry_delay_seconds=0,
            max_attempts=2,
            jitter_factor=lambda: 1.0,
        )
        with self.assertLogs("travelbot.skyscanner_provider", level="WARNING") as logs:
            results = await provider.search(CRITERIA, now=QUERIED_AT)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("Skyscanner attempt 1/2 failed" in line for line in logs.output))

        failing = SkyscannerProvider(
            fetch_page=lambda query: (_ for _ in ()).throw(
                SkyscannerSourceError("permanent error")
            ),
            retry_delay_seconds=0,
            max_attempts=2,
            jitter_factor=lambda: 1.0,
        )
        with self.assertLogs("travelbot.skyscanner_provider", level="WARNING") as logs:
            result = await failing.search(CRITERIA, now=QUERIED_AT)
        self.assertEqual(result[0].status, "error")
        self.assertEqual(result[0].error_message, "permanent error")
        self.assertEqual(result[0].offers, ())
        self.assertTrue(
            any(
                "Skyscanner search TPE->FUK failed reason=request_failed" in line
                for line in logs.output
            )
        )

    async def test_AC1_AC3_fallback_attempted_stops_further_attempts(self) -> None:
        class FallbackFailedTransport:
            def __init__(self) -> None:
                self.calls = 0
                self.closed = False

            def fetch(self, query, *, timeout_seconds=30.0, state=None):
                self.calls += 1
                if state is not None:
                    state.fallback_attempted = True
                raise SkyscannerSourceError("fallback failed")

            def close(self) -> None:
                self.closed = True

        transport = FallbackFailedTransport()
        provider = SkyscannerProvider(
            transport=transport,
            retry_delay_seconds=0,
            max_attempts=3,
        )
        result = await provider.search(CRITERIA, now=QUERIED_AT)
        self.assertEqual(result[0].status, "error")
        self.assertEqual(transport.calls, 1)
        await provider.close()
        self.assertTrue(transport.closed)

    async def test_AC8_provider_timeout_returns_readable_error(self) -> None:
        def slow(query):
            time.sleep(0.2)
            return SkyscannerPage(payload=load_fixture())

        provider = SkyscannerProvider(
            fetch_page=slow,
            per_request_timeout_seconds=0.05,
            max_attempts=1,
        )
        result = await provider.search(CRITERIA, now=QUERIED_AT)
        self.assertEqual(result[0].status, "error")
        self.assertIn("Skyscanner 查詢逾時", result[0].error_message or "")
        self.assertEqual(result[0].offers, ())


if __name__ == "__main__":
    unittest.main()
