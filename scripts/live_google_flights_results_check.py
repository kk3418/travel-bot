#!/usr/bin/env python3
"""Live checks for complete Google Flights result sets.

Reproduces the previously observed gap where the initial HTML payload only
contained two CI+DE itineraries (TPE->FCO / TPE->MXP, 2027-07-05..15,
max_stops=1, unrestricted).  It runs the real provider (headless Chrome +
Google Flights page) and verifies that:

- the page loads complete results (load-more clicked, page result count > old
  two-row subset) and offers include airlines other than CI/DE;
- offers come from the authoritative final RPC payloads, are sorted cheapest
  first and use ``source == "Google Flights"``;
- the initial HTML payload subset is no longer the whole result.

This script requires local Google Chrome and network access, and is
intentionally outside unittest.  Google may rate-limit or serve verification
pages (``sgsync`` / ``/sorry/index``); the transport reports an error rather
than pretending there are no flights.  For live comparison with the Google
Flights page, the printed result count, cheapest offer and offer list are
checked against the page loaded in the same run.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from travelbot.google_flights_provider import (
    SOURCE,
    GoogleFlightsPage,
    GoogleFlightsProvider,
    _default_fetch_page,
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
    min_offers: int = 5
    min_page_results: int = 11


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
        page = captured.get("page")
        page_count = (
            page.result_count if isinstance(page, GoogleFlightsPage) else None
        )
        print(
            f"{case.name}: TPE->{case.destination} "
            f"{case.date_start}..{case.date_end} "
            f"max_stops={case.max_stops} -> status={result.status} "
            f"page_results={page_count} offers={len(offers)}"
        )
        for offer in offers[:10]:
            print(
                f"  {offer.airline_code} {offer.airline} "
                f"tag={offer.airline_tag!r} NT${offer.total_price_twd} "
                f"dep={offer.departure_time.strftime('%H:%M')} "
                f"arr={offer.arrival_time.strftime('%H:%M')}"
            )
        if len(offers) > 10:
            print(f"  ... ({len(offers) - 10} more offers)")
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
            if not isinstance(page, GoogleFlightsPage):
                problems.append("no fetched page captured")
            else:
                if page_count is None:
                    problems.append("no page result count captured")
                elif page_count < case.min_page_results:
                    problems.append(
                        f"page_results={page_count} < "
                        f"min_page_results={case.min_page_results} "
                        "(load-more not completed?)"
                    )
                elif page_count < len(offers):
                    problems.append(
                        f"parsed offers={len(offers)} exceed page results="
                        f"{page_count}"
                    )
                if not page.rpc_responses:
                    problems.append("no Google Flights RPC responses captured")
                elif not any("wrb.fr" in body for body in page.rpc_responses):
                    problems.append("captured RPC bodies contain no wrb.fr frames")
                print(
                    f"  rpc responses={len(page.rpc_responses)} "
                    f"other-airline codes={sorted(other_codes)}"
                )
            if offers:
                cheapest = offers[0]
                print(
                    f"  cheapest: {cheapest.airline_code} {cheapest.airline} "
                    f"NT${cheapest.total_price_twd} "
                    f"{cheapest.departure_time.strftime('%H:%M')}->"
                    f"{cheapest.arrival_time.strftime('%H:%M')}"
                )
        if problems:
            failures += 1
            print("  FAILED assertions:", problems)
        await asyncio.sleep(4.0)
    print(f"\nlive-result-cases: {len(CASES) - failures}/{len(CASES)} passed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_cases()))
