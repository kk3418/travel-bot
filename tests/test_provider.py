from __future__ import annotations

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from travelbot.models import SearchRequest
from travelbot.provider import FlightSourceNotConfigured, UnconfiguredFlightProvider


class UnconfiguredProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_provider_never_returns_fares(self) -> None:
        provider = UnconfiguredFlightProvider()
        request = SearchRequest(
            monitor_id="tokyo",
            destination_id="tokyo",
            origins=("TPE", "TSA"),
            destinations=("NRT", "HND"),
            departure_start=date(2027, 1, 1),
            departure_end=date(2027, 3, 31),
            trip_days=5,
        )
        self.assertFalse(provider.configured)
        with self.assertRaises(FlightSourceNotConfigured):
            await provider.search(
                (request,),
                manual=False,
                now=datetime(2026, 12, 9, tzinfo=ZoneInfo("Asia/Taipei")),
            )


if __name__ == "__main__":
    unittest.main()
