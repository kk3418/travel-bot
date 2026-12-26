#!/usr/bin/env python3
"""Live checks for complete Google Flights result sets.

Reproduces the previously observed gap where the initial HTML payload only
contained two CI+DE itineraries (TPE->FCO / TPE->MXP, 2027-07-05..15,
max_stops=1, unrestricted).  It runs the real provider and verifies that:

- results are no longer limited to the initial HTML payload subset;
- offers include airlines other than CI/DE and are sorted cheapest first;
- every offer from the initial HTML subset is still present in the full result;
- the real Google Flights search page/RPC were used (source is Google Flights).

This script requires network access and is intentionally outside unittest;
Google may rate-limit or serve verification pages.  For AC-2/AC-3 the printed
cheapest offer and full offer list are compared with the Google Flights page
loaded in headless Chrome during behavior verification.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from travelbot.google_flights_provider import (
    GoogleFlightsPage,
    GoogleFlightsProvider,
    SOURCE,
    _default_fetch_page,
    parse_google_flights_page,
)
from travelbot.models import SearchCriteria

TAIPEI = ZoneInfo("Asia/Taipei")
NOW = datetime.now(TAIPEI)


@dataclass(frozen=True)
class ResultCase:
    name: str
    destination: str
    date_start: date
    date_end: date
    max_stops: int = 1
    min_offers: int = 3


CASES: tuple[ResultCase, ...] = (
    ResultCase(
        "tpe-fco-full",
        "FCO",
        date(2027, 7, 5),
        date(2027, 7, 15),
    ),
    ResultCase(
        "tpe-mxp-full",
        "MXP",
        date(2027, 7, 5),
        date(2027, 7, 15),
    ),
)


def _offer_key(offer) -> tuple[object, ...]:
    return (
        offer.airline_code,
        offer.departure_time,
        offer.arrival_time,
        offer.total_price_twd,
        offer.airline_tag,
    )


async def run_cases() -> int:
    failures = 0
    for case in CASES:
        captured: dict[str, object] = {}

        def capture_fetch(query):
            page = _default_fetch_page(query, timeout_seconds=30.0)
            captured["query"] = query
            captured["page"] = page
            return page

        provider = GoogleFlightsProvider(
            fetch_page=capture_fetch,
            request_interval_seconds=1.5,
            retry_delay_seconds=3.0,
            max_attempts=2,
        )
        criteria = SearchCriteria(
            origin="TPE",
            destination=case.destination,
            date_start=case.date_start,
            date_end=case.date_end,
            airlines=(),
        )
        results = await provider.search(
            criteria, now=NOW, max_stops=case.max_stops
        )
        result = results[0]
        offers = result.offers
        print(
            f"{case.name}: TPE->{case.destination} "
            f"{case.date_start}..{case.date_end} "
            f"max_stops={case.max_stops} -> status={result.status} "
            f"offers={len(offers)}"
        )
        for offer in offers:
            print(
                f"  {offer.airline_code} {offer.airline} "
                f"tag={offer.airline_tag!r} NT${offer.total_price_twd} "
                f"dep={offer.departure_time.strftime('%H:%M')} "
                f"arr={offer.arrival_time.strftime('%H:%M')}"
            )
        problems: list[str] = []
        if result.status != "ok":
            problems.append(
                f"status={result.status} error={result.error_message!r}"
            )
        else:
            if len(offers) < case.min_offers:
                problems.append(
                    f"offers={len(offers)} < min_offers={case.min_offers}"
                )
            other_codes = {
                offer.airline_code
                for offer in offers
                if offer.airline_code not in {"CI", "DE"}
            }
            if not other_codes:
                problems.append(
                    "offers contain only CI/DE (initial payload subset)"
                )
            prices = [offer.total_price_twd for offer in offers]
            if prices != sorted(prices):
                problems.append(f"offers are not sorted by price: {prices}")
            if any(offer.source != SOURCE for offer in offers):
                problems.append("offer source is not Google Flights")
            if any(offer.stops != case.max_stops for offer in offers):
                problems.append("offer stops mismatch")
            page = captured.get("page")
            query = captured.get("query")
            if isinstance(page, GoogleFlightsPage) and query is not None:
                initial_parsed = parse_google_flights_page(
                    GoogleFlightsPage(html=page.html)
                )
                initial_offers = provider._parse_offers(
                    initial_parsed,
                    criteria=criteria,
                    departure_date=case.date_start,
                    return_date=case.date_end,
                    query=query,
                    queried_at=NOW,
                    max_stops=case.max_stops,
                )
                initial_keys = {_offer_key(offer) for offer in initial_offers}
                full_keys = {_offer_key(offer) for offer in offers}
                if len(initial_offers) >= len(offers):
                    problems.append(
                        "RPC results did not extend the initial HTML payload "
                        f"(initial={len(initial_offers)}, full={len(offers)})"
                    )
                if not initial_keys <= full_keys:
                    problems.append(
                        "full results are missing initial HTML offers: "
                        f"{sorted(initial_keys - full_keys)}"
                    )
                print(
                    f"  initial-html offers={len(initial_offers)}, "
                    f"full offers={len(offers)}, "
                    f"other-airline codes={sorted(other_codes)}"
                )
            else:
                problems.append("no fetched page captured")
        if problems:
            failures += 1
            print("  FAILED assertions:", problems)
        await asyncio.sleep(3.0)
    print(f"\nlive-result-cases: {len(CASES) - failures}/{len(CASES)} passed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_cases()))
