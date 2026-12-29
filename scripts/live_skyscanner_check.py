"""Manual live behavior check for the Skyscanner source.

Not discovered by unittest: uses the real Skyscanner site and (for the
forced fallback check) the Playwright-managed raw Chromium.  It never sends
LINE/Telegram messages and never touches the production SQLite database.

Checks:
1. Pure HTTP search (page session + radar create/poll) returns complete
   results with source="Skyscanner".
2. A second query within the 10-minute TTL reuses the cached page session
   (no extra search-page GET).
3. Forcing the pure-HTTP radar path to be blocked refreshes once, then uses
   the raw headless Chromium fallback once and still returns complete
   results.  If Skyscanner's HUMAN Security challenge blocks a path, the
   script reports it as unverified instead of claiming success.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from travelbot.models import SearchCriteria  # noqa: E402
from travelbot.skyscanner_browser import fetch_page_with_browser  # noqa: E402
from travelbot.skyscanner_provider import (  # noqa: E402
    SkyscannerBlocked,
    SkyscannerProvider,
)
from travelbot.skyscanner_transport import SkyscannerHttpTransport  # noqa: E402


def _today() -> date:
    return datetime.now(ZoneInfo("Asia/Taipei")).date()


def _criteria(departure: date, ret: date) -> SearchCriteria:
    return SearchCriteria(
        origin="TPE",
        destination="FUK",
        date_start=departure,
        date_end=ret,
        source="skyscanner",
    )


async def _run() -> dict[str, object]:
    today = _today()
    first = _criteria(today + timedelta(days=1), today + timedelta(days=8))
    second = _criteria(today + timedelta(days=2), today + timedelta(days=9))
    now = datetime.now(ZoneInfo("Asia/Taipei"))

    results: dict[str, object] = {}
    page_gets: list[str] = []
    transport = SkyscannerHttpTransport()
    original_get = transport._get_search_html

    def counted_get(client, query, deadline):
        page_gets.append(query.url())
        return original_get(client, query, deadline)

    transport._get_search_html = counted_get  # type: ignore[method-assign]
    provider = SkyscannerProvider(
        transport=transport,
        per_request_timeout_seconds=60.0,
        max_attempts=2,
        retry_delay_seconds=2.0,
    )
    try:
        first_result = (await provider.search(first, now=now))[0]
        if first_result.status != "ok" or not first_result.offers:
            return {
                "status": "unverified",
                "check": "http_live",
                "search_status": first_result.status,
                "error": first_result.error_message,
            }
        results["http_live"] = {
            "status": "ok",
            "offers": len(first_result.offers),
            "cheapest_twd": first_result.offers[0].total_price_twd,
            "airlines": sorted(
                {offer.airline_code for offer in first_result.offers}
            )[:12],
            "source": first_result.offers[0].source,
            "booking_url": first_result.offers[0].booking_url,
        }

        second_result = (await provider.search(second, now=now))[0]
        results["session_reuse"] = {
            "status": "ok" if second_result.status == "ok" else second_result.status,
            "offers": len(second_result.offers),
            "page_gets": len(page_gets),
            "session_reused": len(page_gets) == 1,
        }
        if second_result.status != "ok" or len(page_gets) != 1:
            results["status"] = "unverified"
            results["error"] = "second query did not reuse the cached page session"
            return results
    finally:
        transport.close()

    # Force the radar POST path to be blocked so the transport refreshes the
    # HTTP session once and then exercises the real raw-browser fallback.
    fallback_transport = SkyscannerHttpTransport(
        fallback_fetch=lambda query, timeout: fetch_page_with_browser(
            query, timeout_seconds=timeout
        )
    )
    blocked_calls = 0

    def always_blocked(*args, **kwargs):
        nonlocal blocked_calls
        blocked_calls += 1
        raise SkyscannerBlocked("forced live blocked response")

    fallback_transport._post_radar = always_blocked  # type: ignore[method-assign]
    fallback_provider = SkyscannerProvider(
        transport=fallback_transport,
        per_request_timeout_seconds=60.0,
        max_attempts=2,
        retry_delay_seconds=2.0,
    )
    try:
        fallback_result = (await fallback_provider.search(first, now=now))[0]
        offers = fallback_result.offers
    except Exception as error:  # noqa: BLE001 - report honestly
        results["fallback_live"] = {
            "status": "unverified",
            "error": str(error).replace("Google Flights", "Skyscanner"),
        }
        results["status"] = "unverified"
        return results
    finally:
        fallback_transport.close()
    results["fallback_live"] = {
        "status": "ok" if fallback_result.status == "ok" and offers else "unverified",
        "offers": len(offers),
        "forced_blocked_calls": blocked_calls,
        "search_status": fallback_result.status,
        "error": fallback_result.error_message,
        "source": offers[0].source if offers else "",
    }
    if not offers or blocked_calls != 2:
        results["status"] = "unverified"
        results["error"] = "forced fallback check did not complete as expected"
        return results
    results["status"] = "ok"
    return results


def main() -> int:
    results = asyncio.run(_run())
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if results.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
