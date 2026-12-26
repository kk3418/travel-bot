"""Live fast-flights checks for restricted airline allowlists.

Runs real Google Flights requests through FastFlightsProvider (no mocks) and
inspects the parsed payload to verify multi-airline (MULTI) acceptance,
marketing-carrier allowlisting for shared flights (A-marketed, B-operated),
first-marketing-code primary selection, and rejection. Cases cover the logged
TPE->FCO CI+DE itinerary, Europe/US routes and TPE->NRT NH-marketed
BR-operated shared flights. Fixed dates and inventory can change over time;
re-run against current Google Flights data. This script is intentionally
outside the unit test suite because it requires network access to Google
Flights and can be rate-limited.

Usage:
    PYTHONPATH=. .venv/bin/python scripts/live_fast_flights_multi_check.py
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fast_flights.parser import ResultList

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
    expect_codeshare: bool = False


LIVE_CASES: tuple[LiveCase, ...] = (
    # ANA-marketed flight operated by EVA Air (shared flight number).
    LiveCase(
        "nh-tpe-nrt-codeshare",
        "TPE",
        "NRT",
        date(2027, 2, 8),
        date(2027, 2, 13),
        ("NH",),
        0,
        1,
        frozenset({"NH"}),
        False,
        True,
    ),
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


def _item_marketing_details(item) -> tuple[object, ...] | str | None:
    segments = getattr(item, "flights", None)
    if not isinstance(segments, list) or not segments:
        return None
    details = [getattr(segment, "airline_details", None) for segment in segments]
    if any(detail is None for detail in details):
        return None
    for detail in details:
        if (
            not getattr(detail, "valid", False)
            or getattr(detail, "operating", None) is None
            or not getattr(detail, "marketing", ())
        ):
            return "invalid"
    return tuple(details)


def _item_endpoint_times(item) -> tuple[str, str] | None:
    segments = getattr(item, "flights", None)
    if not isinstance(segments, list) or not segments:
        return None
    dep = getattr(getattr(segments[0], "departure", None), "time", None)
    arr = getattr(getattr(segments[-1], "arrival", None), "time", None)
    try:
        return (
            f"{int(dep[0]):02d}:{int(dep[1]):02d}",
            f"{int(arr[0]):02d}:{int(arr[1]):02d}",
        )
    except (TypeError, ValueError, IndexError):
        return None


def _offer_matches_item(
    offer,
    item,
    *,
    stops: int,
    primary_code: str | None = None,
) -> bool:
    if offer.total_price_twd != getattr(item, "price", None):
        return False
    if offer.stops != stops:
        return False
    if primary_code is not None and offer.airline_code != primary_code:
        return False
    times = _item_endpoint_times(item)
    if times is None:
        return False
    return (
        offer.departure_time.strftime("%H:%M") == times[0]
        and offer.arrival_time.strftime("%H:%M") == times[1]
    )


def _check_marketing_items(case: LiveCase, parsed, result) -> tuple[list[str], int, int, int]:
    problems: list[str] = []
    allowed = set(case.airlines)
    accepted_count = 0
    accepted_multi_count = 0
    rejected_count = 0
    for index, item in enumerate(parsed):
        details = _item_marketing_details(item)
        if details is None:
            continue
        if details == "invalid":
            rejected_count += 1
            if any(
                _offer_matches_item(offer, item, stops=case.max_stops)
                for offer in result.offers
            ):
                problems.append(
                    f"item {index} with invalid marketing/operating data appeared in offers"
                )
            continue
        marketing_codes = [
            carrier.code
            for detail in details
            for carrier in detail.marketing
        ]
        primary = details[0].marketing[0].code
        if not marketing_codes or not set(marketing_codes) <= allowed:
            rejected_count += 1
            if any(
                _offer_matches_item(
                    offer,
                    item,
                    stops=case.max_stops,
                    primary_code=primary,
                )
                for offer in result.offers
            ):
                problems.append(
                    f"item {index} marketing {marketing_codes} outside allowlist appeared in offers"
                )
            continue
        accepted_count += 1
        if str(getattr(item, "type", "")).strip().lower() == "multi":
            accepted_multi_count += 1
        matched = any(
            _offer_matches_item(
                offer,
                item,
                stops=case.max_stops,
                primary_code=primary,
            )
            for offer in result.offers
        )
        if not matched:
            problems.append(
                f"item {index} (marketing={marketing_codes}, price={item.price}) not in offers "
                f"with primary {primary} and stops={case.max_stops}"
            )
    if case.expect_multi and accepted_multi_count == 0:
        problems.append(
            f"expected at least one allowlisted raw MULTI item, got "
            f"accepted_multi={accepted_multi_count} rejected={rejected_count}"
        )
    return problems, accepted_count, accepted_multi_count, rejected_count


def _check_rejected_items(
    provider: FastFlightsProvider,
    parsed,
    *,
    query,
    criteria: SearchCriteria,
    departure_date: date,
    return_date: date,
    max_stops: int,
) -> tuple[list[str], int]:
    problems: list[str] = []
    allowed = set(criteria.airlines)
    rejected_expected = 0
    for index, item in enumerate(parsed):
        details = _item_marketing_details(item)
        if details is None:
            continue
        if details != "invalid":
            marketing_codes = {
                carrier.code
                for detail in details
                for carrier in detail.marketing
            }
            if marketing_codes and marketing_codes <= allowed:
                continue
        rejected_expected += 1
        single = ResultList()
        single.metadata = getattr(parsed, "metadata", None)
        single.append(item)
        offers = provider._parse_offers(
            single,
            criteria=criteria,
            departure_date=departure_date,
            return_date=return_date,
            query=query,
            queried_at=NOW,
            max_stops=max_stops,
        )
        if offers:
            problems.append(
                f"item {index} (marketing={details if details == 'invalid' else sorted(marketing_codes)}) "
                f"was accepted with allowlist {sorted(allowed)}"
            )
    return problems, rejected_expected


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
            if case.expect_codeshare and not any(
                "（承攬：" in offer.airline for offer in result.offers
            ):
                problems.append("expected a shared-flight airline label with 承攬")
            parsed = captured.get("parsed")
            if parsed is not None:
                (
                    marketing_problems,
                    accepted_items,
                    accepted_multi,
                    rejected_items,
                ) = _check_marketing_items(case, parsed, result)
                problems.extend(marketing_problems)
                print(
                    f"  raw items: accepted={accepted_items} "
                    f"accepted_multi={accepted_multi} rejected={rejected_items}"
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
                    rejection_problems, rejected_expected = _check_rejected_items(
                        provider,
                        parsed,
                        query=query,
                        criteria=restricted,
                        departure_date=case.date_start,
                        return_date=case.date_end,
                        max_stops=case.max_stops,
                    )
                    problems.extend(rejection_problems)
                    print(
                        "  allowlist rejection check: rejected_expected_items="
                        f"{rejected_expected} problems={len(rejection_problems)}"
                    )

            # The same parsed NH/BR shared flights must be rejected when only
            # the operating carrier BR is selected.
            if case.name == "nh-tpe-nrt-codeshare" and parsed is not None:
                restricted = SearchCriteria(
                    origin=criteria.origin,
                    destination=criteria.destination,
                    date_start=criteria.date_start,
                    date_end=criteria.date_end,
                    airlines=("BR",),
                )
                query = captured.get("query")
                if query is None:
                    problems.append("no query captured for codeshare rejection check")
                else:
                    rejection_problems, rejected_expected = _check_rejected_items(
                        provider,
                        parsed,
                        query=query,
                        criteria=restricted,
                        departure_date=case.date_start,
                        return_date=case.date_end,
                        max_stops=case.max_stops,
                    )
                    problems.extend(rejection_problems)
                    print(
                        "  codeshare rejection check: rejected_expected_items="
                        f"{rejected_expected} problems={len(rejection_problems)}"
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
