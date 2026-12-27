"""Unit tests for the Google Flights tfs query encoder/decoder."""

from __future__ import annotations

import base64
import unittest
from datetime import date

from travelbot.google_flights_query import (
    FlightLegQuery,
    GoogleFlightsQuery,
    decode_query,
    decode_tfs,
)


class GoogleFlightsQueryTests(unittest.TestCase):
    def test_AC4_encode_decode_round_trip(self) -> None:
        query = GoogleFlightsQuery(
            legs=(
                FlightLegQuery(
                    date=date(2027, 7, 5),
                    from_airport="TPE",
                    to_airport="FCO",
                    max_stops=1,
                    airlines=(),
                ),
                FlightLegQuery(
                    date=date(2027, 7, 15),
                    from_airport="FCO",
                    to_airport="TPE",
                    max_stops=1,
                    airlines=(),
                ),
            )
        )
        decoded = decode_query(query)
        self.assertEqual(decoded.trip, 1)
        self.assertEqual(decoded.seat, 1)
        self.assertEqual(decoded.passengers, (1,))
        self.assertEqual(len(decoded.legs), 2)
        self.assertEqual(decoded.legs[0].date, "2027-07-05")
        self.assertEqual(decoded.legs[0].from_airport, "TPE")
        self.assertEqual(decoded.legs[0].to_airport, "FCO")
        self.assertEqual(decoded.legs[0].max_stops, 1)
        self.assertEqual(decoded.legs[0].airlines, ())
        self.assertEqual(decoded.legs[1].date, "2027-07-15")
        self.assertEqual(decoded.legs[1].from_airport, "FCO")
        self.assertEqual(decoded.legs[1].to_airport, "TPE")
        self.assertEqual(decoded.legs[1].max_stops, 1)
        self.assertEqual(decoded.legs[1].airlines, ())
        self.assertEqual(
            query.url(),
            "https://www.google.com/travel/flights/search?tfs="
            + query.to_str()
            + "&hl=zh-TW&curr=TWD",
        )
        self.assertEqual(
            query.params(),
            {"tfs": query.to_str(), "hl": "zh-TW", "curr": "TWD"},
        )

    def test_AC4_golden_bytes_match_reference_encoding(self) -> None:
        legs = (
            FlightLegQuery(
                date=date(2027, 2, 8),
                from_airport="TPE",
                to_airport="FUK",
                max_stops=0,
            ),
            FlightLegQuery(
                date=date(2027, 2, 13),
                from_airport="FUK",
                to_airport="TPE",
                max_stops=0,
            ),
        )
        query = GoogleFlightsQuery(legs=legs)
        self.assertEqual(
            query.to_str(),
            "GhwSCjIwMjctMDItMDgoAGoFEgNUUEVyBRIDRlVLGhwSCjIwMjct"
            "MDItMTMoAGoFEgNGVUtyBRIDVFBFQgEBSAGYAQE=",
        )
        one_stop = GoogleFlightsQuery(
            legs=tuple(
                FlightLegQuery(
                    date=leg.date,
                    from_airport=leg.from_airport,
                    to_airport=leg.to_airport,
                    max_stops=1,
                )
                for leg in legs
            )
        )
        self.assertEqual(
            one_stop.to_str(),
            "GhwSCjIwMjctMDItMDgoAWoFEgNUUEVyBRIDRlVLGhwSCjIwMjct"
            "MDItMTMoAWoFEgNGVUtyBRIDVFBFQgEBSAGYAQE=",
        )

    def test_AC4_golden_bytes_for_unrestricted_and_two_stops(self) -> None:
        def make(max_stops):
            return GoogleFlightsQuery(
                legs=tuple(
                    FlightLegQuery(
                        date=date(2027, 2, 8 + offset * 5),
                        from_airport=origin,
                        to_airport=destination,
                        max_stops=max_stops,
                    )
                    for offset, (origin, destination) in enumerate(
                        (("TPE", "FUK"), ("FUK", "TPE"))
                    )
                )
            )

        unrestricted = make(None)
        self.assertEqual(
            unrestricted.to_str(),
            "GhoSCjIwMjctMDItMDhqBRIDVFBFcgUSA0ZVSxoaEgoyMDI3LTAyLTEz"
            "agUSA0ZVS3IFEgNUUEVCAQFIAZgBAQ==",
        )
        self.assertIsNone(decode_query(unrestricted).legs[0].max_stops)
        two_stops = make(2)
        self.assertEqual(
            two_stops.to_str(),
            "GhwSCjIwMjctMDItMDgoAmoFEgNUUEVyBRIDRlVLGhwSCjIwMjct"
            "MDItMTMoAmoFEgNGVUtyBRIDVFBFQgEBSAGYAQE=",
        )
        self.assertEqual(
            [leg.max_stops for leg in decode_query(two_stops).legs],
            [2, 2],
        )

    def test_AC4_decode_reads_unpacked_passengers(self) -> None:
        # proto3 repeated enum field 8, unpacked varint value 1 (ADULT).
        tfs = base64.b64encode(b"\x40\x01").decode("ascii")
        decoded = decode_tfs(tfs)
        self.assertEqual(decoded.passengers, (1,))
        self.assertEqual(decoded.legs, ())

    def test_AC4_decode_detects_airline_filter_when_present(self) -> None:
        query = GoogleFlightsQuery(
            legs=(
                FlightLegQuery(
                    date=date(2027, 2, 8),
                    from_airport="TPE",
                    to_airport="FUK",
                    max_stops=0,
                    airlines=("CI", "BR"),
                ),
            )
        )
        decoded = decode_query(query)
        self.assertEqual(decoded.legs[0].airlines, ("CI", "BR"))

    def test_decode_rejects_truncated_payload(self) -> None:
        with self.assertRaises(ValueError):
            decode_tfs(base64.b64encode(b"\x1a\x05\x12").decode("ascii"))


if __name__ == "__main__":
    unittest.main()
