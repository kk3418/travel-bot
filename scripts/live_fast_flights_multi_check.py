"""Live fast-flights checks for multi-airline (MULTI) itineraries.

Runs real Google Flights requests through FastFlightsProvider (no mocks) and
inspects the raw parsed fast-flights payload to verify MULTI acceptance,
first-carrier primary selection, and allowlist rejection. Cases cover the
logged TPE->FCO CI+DE itinerary plus Europe and US routes. Fixed dates and
inventory can change over time; re-run against current Google Flights data.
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

from travelbot.fast_flights_provider import (
    FastFlightsProvider,
    _default_fetch_html,
    parse_fast_flights,
)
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
    expect_multi: bool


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
        True,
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
        True,
    ),
    # Mixed single + multi (CX + AF) result set.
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
        True,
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
        False,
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
        False,
    ),
)


def _check_multi_items(case: LiveCase, parsed, result) -> tuple[list[str], int, int]:
    problems: list[str] = []
    metadata = getattr(parsed, "metadata", None)
    if metadata is None:
        return ["parsed result has no metadata"], 0, 0
    name_to_code = {
        str(airline.name): str(airline.code).upper()
        for airline in metadata.airlines
    }
    multi_items = [
        item
        for item in parsed
        if str(getattr(item, "type", "")).strip().lower() == "multi"
    ]
    allowed = set(case.airlines)
    accepted_count = 0
    rejected_count = 0
    for index, item in enumerate(multi_items):
        names = getattr(item, "airlines", None)
        if not isinstance(names, list) or not names:
            problems.append(f"MULTI item {index} has invalid airlines list: {names!r}")
            rejected_count += 1
            continue
        mapped: list[str] = []
        unknown: list[str] = []
        for name in names:
            code = name_to_code.get(str(name))
            if code is None:
                unknown.append(str(name))
            else:
                mapped.append(code)
        price = getattr(item, "price", None)
        if unknown:
            rejected_count += 1
            if any(
                offer.total_price_twd == price and offer.airline_code in mapped
                for offer in result.offers
            ):
                problems.append(
                    f"unverifiable MULTI item {index} ({unknown}) appeared in offers"
                )
            continue
        if not set(mapped) <= allowed:
            rejected_count += 1
            if any(
                offer.total_price_twd == price and offer.airline_code == mapped[0]
                for offer in result.offers
            ):
                problems.append(
                    f"MULTI item {index} {mapped} outside allowlist appeared in offers"
                )
            continue
        accepted_count += 1
        expected_primary = mapped[0]
        matched = any(
            offer.total_price_twd == price
            and offer.airline_code == expected_primary
            and offer.stops == case.max_stops
            for offer in result.offers
        )
        if not matched:
            problems.append(
                f"MULTI item {index} ({mapped}, price={price}) not in offers "
                f"with primary {expected_primary} and stops={case.max_stops}"
            )
    if case.expect_multi and accepted_count == 0:
        problems.append(
            f"expected at least one allowlisted raw MULTI item, got "
            f"accepted={accepted_count} rejected={rejected_count}"
        )
    return problems, accepted_count, rejected_count


async def run_cases() -> int:
    captured: dict[str, object] = {}

    def capture_fetch(query):
        captured["query"] = query
        return _default_fetch_html(query)

    def capture_parse(html):
        parsed = parse_fast_flights(html)
        captured["parsed"] = parsed
        return parsed

    provider = FastFlightsProvider(
        fetch_html=capture_fetch,
        parse_html=capture_parse,
    )
    failures = 0
    try:
        for case in LIVE_CASES:
            captured.clear()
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
            problems: list[str] = []
            codes = {offer.airline_code for offer in result.offers}
            if result.status != "ok":
                problems.append(f"status={result.status}")
            if len(result.offers) < case.min_offers:
                problems.append(
                    f"offers={len(result.offers)} < min_offers={case.min_offers}"
                )
            if not (case.required_codes <= codes):
                problems.append(
                    f"required codes {sorted(case.required_codes)} "
                    f"not in {sorted(codes)}"
                )
            if any(offer.stops != case.max_stops for offer in result.offers):
                problems.append("offer stops mismatch")
            if any(offer.airline_code not in case.airlines for offer in result.offers):
                problems.append("offer airline outside allowlist")
            parsed = captured.get("parsed")
            if parsed is not None:
                multi_problems, accepted_multi, rejected_multi = _check_multi_items(
                    case, parsed, result
                )
                problems.extend(multi_problems)
                print(
                    f"  raw MULTI items: accepted={accepted_multi} "
                    f"rejected={rejected_multi}"
                )
            else:
                problems.append("no parsed payload captured")

            # Verify real parsed MULTI payload is rejected when allowlist is
            # missing the second carrier (no extra Google request needed).
            if case.name == "log-fco-ci-de" and parsed is not None:
                restricted = SearchCriteria(
                    origin=criteria.origin,
                    destination=criteria.destination,
                    date_start=criteria.date_start,
                    date_end=criteria.date_end,
                    airlines=("CI",),
                )
                query = captured.get("query")
                if query is None:
                    problems.append("no query captured for allowlist rejection check")
                else:
                    restricted_offers = provider._parse_offers(
                        parsed,
                        criteria=restricted,
                        departure_date=case.date_start,
                        return_date=case.date_end,
                        query=query,
                        queried_at=NOW,
                        max_stops=case.max_stops,
                    )
                    if restricted_offers:
                        problems.append(
                            "real MULTI item was accepted despite DE missing "
                            "from allowlist"
                        )
                    else:
                        print(
                            "  allowlist rejection check: real MULTI item "
                            "dropped without DE (offers=0)"
                        )

            if problems:
                failures += 1
                print("  FAILED assertions:", problems)
            await asyncio.sleep(2.0)
    finally:
        await provider.close()
    print(f"\nlive-cases: {len(LIVE_CASES) - failures}/{len(LIVE_CASES)} passed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_cases()))
