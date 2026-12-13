from __future__ import annotations

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from travelbot.models import SearchPlan
from travelbot.provider import FlightSourceNotConfigured, UnconfiguredFlightProvider


class UnconfiguredProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_provider_never_returns_fares(self) -> None:
        provider = UnconfiguredFlightProvider()
        plan = SearchPlan(
            origin="TPE",
            destination="FUK",
            departure_dates=(date(2027, 2, 8),),
            trip_days=6,
            airlines=("CI", "BR", "IT"),
        )
        self.assertFalse(provider.configured)
        with self.assertRaises(FlightSourceNotConfigured):
            await provider.search(
                plan,
                now=datetime(2026, 12, 14, tzinfo=ZoneInfo("Asia/Taipei")),
            )


if __name__ == "__main__":
    unittest.main()
