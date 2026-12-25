"""Live fast-flights checks for multi-airline (MULTI) itineraries.

Runs real Google Flights requests through FastFlightsProvider (no mocks).
Cases cover the logged TPE->FCO CI+DE itinerary plus Europe and US routes.
This script is intentionally outside the unit test suite because it requires
network access to Google Flights and can be rate-limited.

Usage:
    PYTHONPATH=. .venv/bin/python scripts/live_fast_flights_multi_check.py
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from travelbot.fast_flights_provider import FastFlightsProvider
from travelbot.models import SearchCriteria

NOW = datetime(2026, 12, 25, 17, 0, tzinfo=ZoneInfo("Asia/Taipei"))


@dataclass(frozen=True)
class LiveCase:
    name: str
    origin: str
    destination: str
    date_start: date
    date_end: date
    airlines: tuple[str, ...]
    max_stops: int
    min_offers: int
    required_codes: frozenset[str]


LIVE_CASES: tuple[LiveCase, ...] = (
    # Logged CI + DE multi-airline itinerary: only MULTI results exist.
    LiveCase(
        "log-fco-ci-de",
        "TPE",
        "FCO",
        date(2027, 7, 5),
        date(2027, 7, 15),
        ("CI", "DE"),
        1,
        1,
        frozenset({"CI"}),
    ),
    LiveCase(
        "mxp-ci-de",
        "TPE",
        "MXP",
        date(2027, 7, 5),
        date(2027, 7, 15),
        ("CI", "DE"),
        1,
        1,
        frozenset({"CI"}),
    ),
    # Mixed single + multi (CX + AF) result set: >=2 proves the multi was kept.
    LiveCase(
        "cdg-cx-af",
        "TPE",
        "CDG",
        date(2027, 4, 8),
        date(2027, 4, 15),
        ("CX", "AF"),
        1,
        2,
        frozenset({"CX"}),
    ),
    LiveCase(
        "jfk-us",
        "TPE",
        "JFK",
        date(2027, 7, 5),
        date(2027, 7, 15),
        ("PR", "TK", "CX", "DL"),
        1,
        4,
        frozenset({"PR", "CX", "DL"}),
    ),
    LiveCase(
        "lax-us",
        "TPE",
        "LAX",
        date(2027, 7, 5),
        date(2027, 7, 15),
        ("CX", "PR", "KE"),
        1,
        3,
        frozenset({"CX", "PR"}),
    ),
)


async def run_cases() -> int:
    provider = FastFlightsProvider()
    failures = 0
    try:
        for case in LIVE_CASES:
            criteria = SearchCriteria(
                origin=case.origin,
                destination=case.destination,
                date_start=case.date_start,
                date_end=case.date_end,
                airlines=case.airlines,
            )
            results = await provider.search(
                criteria, now=NOW, max_stops=case.max_stops
            )
            result = results[0]
            print(
                f"{case.name}: {case.origin}->{case.destination} "
                f"{case.date_start}..{case.date_end} "
                f"airlines={','.join(case.airlines)} "
                f"max_stops={case.max_stops} -> status={result.status} "
                f"offers={len(result.offers)}"
            )
            for offer in result.offers:
                print(
                    f"  {offer.airline_code} {offer.airline} "
                    f"NT${offer.total_price_twd} stops={offer.stops} "
                    f"dep={offer.departure_time.strftime('%H:%M')} "
                    f"arr={offer.arrival_time.strftime('%H:%M')}"
                )
            codes = {offer.airline_code for offer in result.offers}
            ok = (
                result.status == "ok"
                and len(result.offers) >= case.min_offers
                and case.required_codes <= codes
                and all(offer.stops == case.max_stops for offer in result.offers)
                and all(
                    offer.airline_code in case.airlines
                    for offer in result.offers
                )
            )
            if not ok:
                failures += 1
                print(
                    "  FAILED assertions:",
                    {
                        "status": result.status,
                        "offers": len(result.offers),
                        "codes": sorted(codes),
                        "required_codes": sorted(case.required_codes),
                    },
                )
            await asyncio.sleep(2.0)
    finally:
        await provider.close()
    print(f"\nlive-cases: {len(LIVE_CASES) - failures}/{len(LIVE_CASES)} passed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_cases()))
