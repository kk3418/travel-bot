"""Unit tests for Google Flights page sessions, RPC builders and signing cache."""

from __future__ import annotations

import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from travelbot.google_flights_provider import build_query
from travelbot.google_flights_signing import (
    GoogleFlightsSession,
    GoogleFlightsSigner,
    GoogleFlightsSigningError,
    WIZ_GLOBAL_DATA_MARKER,
    build_rpc_freq,
    build_rpc_inner,
    extract_ds1_token,
    extract_wiz_global_data,
    parse_page_session,
)
from travelbot.models import SearchCriteria


def make_query(*, max_stops: int | None = 1):
    return build_query(
        SearchCriteria(
            origin="TPE",
            destination="FCO",
            date_start=date(2027, 7, 5),
            date_end=date(2027, 7, 15),
            airlines=(),
        ),
        date(2027, 7, 5),
        date(2027, 7, 15),
        max_stops=max_stops,
    )


def make_search_html(
    *,
    f_sid: str | int = "-773902021903484408",
    bl: str = "boq_travel-frontend-flights-ui_20261218.01_p0",
    mns_ubf: str = "%.@.[\"program\",null,\"token\"]",
    extra_wiz: dict | None = None,
) -> str:
    wiz = {
        "FdrFJe": f_sid,
        "cfb2h": bl,
        "mnsUbf": mns_ubf,
        "other": {"nested": "brace } inside string"},
    }
    if extra_wiz:
        wiz.update(extra_wiz)
    return (
        "<html><head><script>window.WIZ_global_data = "
        + json.dumps(wiz, ensure_ascii=False)
        + ";</script></head><body></body></html>"
    )


class ExtractWizGlobalDataTests(unittest.TestCase):
    def test_extracts_nested_json_object_and_strings_with_braces(self) -> None:
        html = make_search_html()
        wiz = extract_wiz_global_data(html)
        self.assertEqual(wiz["FdrFJe"], "-773902021903484408")
        self.assertEqual(wiz["cfb2h"], "boq_travel-frontend-flights-ui_20261218.01_p0")
        self.assertEqual(wiz["mnsUbf"], "%.@.[\"program\",null,\"token\"]")
        self.assertEqual(wiz["other"]["nested"], "brace } inside string")

    def test_missing_marker_malformed_or_non_object_raises(self) -> None:
        for html in (
            "<html></html>",
            "<html>window.WIZ_global_data = {broken</html>",
            "<html>window.WIZ_global_data = []</html>",
            "<html>window.WIZ_global_data = {\"a\": \"unterminated</html>",
        ):
            with self.subTest(html=html):
                with self.assertRaises(GoogleFlightsSigningError):
                    extract_wiz_global_data(html)

    def test_marker_without_assignment_brace_raises(self) -> None:
        with self.assertRaises(GoogleFlightsSigningError):
            extract_wiz_global_data(WIZ_GLOBAL_DATA_MARKER)


class Ds1TokenAndSessionTests(unittest.TestCase):
    def test_extract_ds1_token_from_payload(self) -> None:
        payload = [[None, None, None, None, "abc-token"], []] + [None] * 6
        self.assertEqual(extract_ds1_token(payload), "abc-token")

    def test_extract_ds1_token_rejects_invalid_shapes(self) -> None:
        for payload in (
            None,
            [],
            [None],
            [[None, None, None, None]],
            [[None, None, None, None, ""]],
            [[None, None, None, None, 123]],
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(GoogleFlightsSigningError):
                    extract_ds1_token(payload)

    def test_parse_page_session_accepts_int_or_str_fsid(self) -> None:
        session = parse_page_session(
            make_search_html(f_sid=12345),
            ds_token="ds-token",
            fetched_at=10.0,
        )
        self.assertEqual(session.f_sid, "12345")
        self.assertEqual(session.bl, "boq_travel-frontend-flights-ui_20261218.01_p0")
        self.assertEqual(session.ds_token, "ds-token")
        self.assertEqual(session.fetched_at, 10.0)
        self.assertIn("WIZ_global_data", session.html)

    def test_parse_page_session_requires_all_fields(self) -> None:
        cases = [
            (make_search_html(), ""),
            (make_search_html(f_sid=""), "ds-token"),
            (make_search_html(f_sid=True), "ds-token"),
            (make_search_html(bl=""), "ds-token"),
            (make_search_html(mns_ubf=""), "ds-token"),
            ("<html></html>", "ds-token"),
        ]
        for html, token in cases:
            with self.subTest(html=html[:80], token=token):
                with self.assertRaises(GoogleFlightsSigningError):
                    parse_page_session(html, ds_token=token)


class BuildRpcRequestTests(unittest.TestCase):
    def test_build_rpc_inner_round_trip_structure_and_max_stops_mapping(self) -> None:
        expected_codes = {None: 0, 0: 1, 1: 2, 2: 3}
        token = "ds-token"
        for max_stops, code in expected_codes.items():
            with self.subTest(max_stops=max_stops):
                query = make_query(max_stops=max_stops)
                inner = build_rpc_inner(query, token, load_more=False)
                self.assertEqual(inner[0], [None, None, None, token])
                self.assertEqual(inner[2], 0)
                self.assertEqual(inner[3], 0)
                self.assertEqual(inner[4], 0)
                self.assertEqual(inner[5], 1)
                legs = inner[1][13]
                self.assertEqual(len(legs), 2)
                self.assertEqual(legs[0][0], [[["TPE", 0]]])
                self.assertEqual(legs[0][1], [[["FCO", 0]]])
                self.assertEqual(legs[0][3], code)
                self.assertEqual(legs[0][6], "2027-07-05")
                self.assertEqual(legs[0][14], 3)
                self.assertEqual(legs[1][0], [[["FCO", 0]]])
                self.assertEqual(legs[1][1], [[["TPE", 0]]])
                self.assertEqual(legs[1][3], code)
                self.assertEqual(legs[1][6], "2027-07-15")

    def test_build_rpc_inner_load_more_shape(self) -> None:
        query = make_query(max_stops=1)
        inner = build_rpc_inner(query, "ds-token", load_more=True)
        self.assertEqual(inner[0], [])
        self.assertEqual(inner[3], 1)
        self.assertEqual(inner[1][13], build_rpc_inner(query, "ds-token", load_more=False)[1][13])

    def test_build_rpc_freq_serializes_outer_colon_with_inner_json_string(self) -> None:
        query = make_query(max_stops=1)
        freq = build_rpc_freq(query, "ds-token", load_more=False)
        outer = json.loads(freq)
        self.assertEqual(len(outer), 2)
        self.assertIsNone(outer[0])
        self.assertIsInstance(outer[1], str)
        inner = json.loads(outer[1])
        self.assertEqual(inner, build_rpc_inner(query, "ds-token"))
        self.assertNotIn(" ", outer[1])
        self.assertEqual(freq, json.dumps(outer, ensure_ascii=False, separators=(",", ":")))

    def test_build_rpc_freq_differs_by_query_body_and_load_more(self) -> None:
        query = make_query(max_stops=1)
        initial = build_rpc_freq(query, "tok", load_more=False)
        load_more = build_rpc_freq(query, "tok", load_more=True)
        other_query = build_query(
            SearchCriteria(
                origin="TPE",
                destination="NRT",
                date_start=date(2027, 8, 1),
                date_end=date(2027, 8, 8),
                airlines=(),
            ),
            date(2027, 8, 1),
            date(2027, 8, 8),
            max_stops=None,
        )
        other = build_rpc_freq(other_query, "tok", load_more=False)
        self.assertNotEqual(initial, load_more)
        self.assertNotEqual(initial, other)


class SignerCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.calls: list[tuple[str, str, str, list[tuple[str, str]], float]] = []
        self.clock = lambda: self.now

    def test_signature_cache_reuses_exact_freq_and_hashes_body(self) -> None:
        def sign_func(html, page_url, mns_ubf, cases, timeout):
            self.calls.append((html, page_url, mns_ubf, list(cases), timeout))
            return [
                SimpleNamespace(name=name, header=f"header-{name}-{len(cases)}")
                for name, _ in cases
            ]

        signer = GoogleFlightsSigner(sign_func=sign_func, clock=self.clock)
        session = parse_page_session(
            make_search_html(), ds_token="tok", fetched_at=self.now
        )
        headers = signer.sign(
            session,
            [("initial", "freq-a"), ("loadmore", "freq-b")],
            page_url="https://www.google.com/a",
            timeout_seconds=5.0,
        )
        self.assertEqual(
            headers,
            {"initial": "header-initial-2", "loadmore": "header-loadmore-2"},
        )
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][3], [("initial", "freq-a"), ("loadmore", "freq-b")])

        cached = signer.sign(
            session,
            [("initial", "freq-a"), ("loadmore", "freq-b")],
            page_url="https://www.google.com/b",
            timeout_seconds=5.0,
        )
        self.assertEqual(cached, headers)
        self.assertEqual(len(self.calls), 1)

        signer.sign(
            session,
            [("initial", "freq-other")],
            page_url="https://www.google.com/b",
            timeout_seconds=5.0,
        )
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][3], [("initial", "freq-other")])

    def test_empty_cases_returns_empty_without_signing(self) -> None:
        def sign_func(*args):
            raise AssertionError("must not sign empty cases")

        signer = GoogleFlightsSigner(sign_func=sign_func, clock=self.clock)
        session = parse_page_session(make_search_html(), ds_token="tok")
        self.assertEqual(
            signer.sign(
                session, [], page_url="https://www.google.com/a", timeout_seconds=1.0
            ),
            {},
        )

    def test_session_and_signature_ttl_and_invalidation(self) -> None:
        def sign_func(html, page_url, mns_ubf, cases, timeout):
            self.calls.append((html, page_url, mns_ubf, list(cases), timeout))
            return [SimpleNamespace(name=name, header=f"h-{self.now}") for name, _ in cases]

        signer = GoogleFlightsSigner(
            sign_func=sign_func,
            clock=self.clock,
            session_ttl_seconds=5.0,
            signature_ttl_seconds=5.0,
        )
        session = parse_page_session(
            make_search_html(), ds_token="tok", fetched_at=self.now
        )
        signer.store_session(session)
        self.assertIs(signer.get_session(), session)

        self.now += 5.0
        self.assertIs(signer.get_session(), session)
        self.now += 0.1
        self.assertIsNone(signer.get_session())
        session = parse_page_session(
            make_search_html(), ds_token="tok", fetched_at=self.now
        )
        signer.store_session(session)
        headers = signer.sign(
            session,
            [("initial", "freq")],
            page_url="https://www.google.com/a",
            timeout_seconds=1.0,
        )
        self.assertEqual(headers["initial"], "h-1005.1")
        self.assertEqual(len(self.calls), 1)
        self.now += 3.0
        headers = signer.sign(
            session,
            [("initial", "freq")],
            page_url="https://www.google.com/a",
            timeout_seconds=1.0,
        )
        self.assertEqual(headers["initial"], "h-1005.1")
        self.assertEqual(len(self.calls), 1)
        self.now += 2.1
        headers = signer.sign(
            session,
            [("initial", "freq")],
            page_url="https://www.google.com/a",
            timeout_seconds=1.0,
        )
        self.assertEqual(headers["initial"], "h-1010.2")
        self.assertEqual(len(self.calls), 2)

        signer.invalidate_signatures()
        signer.sign(
            session,
            [("initial", "freq")],
            page_url="https://www.google.com/a",
            timeout_seconds=1.0,
        )
        self.assertEqual(len(self.calls), 3)
        signer.invalidate()
        self.assertIsNone(signer.get_session())

    def test_new_session_with_different_fsid_clears_signature_cache(self) -> None:
        def sign_func(html, page_url, mns_ubf, cases, timeout):
            self.calls.append((html, page_url, mns_ubf, list(cases), timeout))
            return [SimpleNamespace(name=name, header=f"sig-{html}") for name, _ in cases]

        signer = GoogleFlightsSigner(sign_func=sign_func, clock=self.clock)
        session_a = parse_page_session(
            make_search_html(f_sid="111"), ds_token="tok", fetched_at=self.now
        )
        signer.store_session(session_a)
        signer.sign(
            session_a,
            [("initial", "freq")],
            page_url="https://www.google.com/a",
            timeout_seconds=1.0,
        )
        session_b = parse_page_session(
            make_search_html(f_sid="222"), ds_token="tok", fetched_at=self.now
        )
        signer.store_session(session_b)
        headers = signer.sign(
            session_b,
            [("initial", "freq")],
            page_url="https://www.google.com/a",
            timeout_seconds=1.0,
        )
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(headers["initial"].startswith("sig-"))

    def test_default_ttl_keeps_session_for_ten_minutes(self) -> None:
        signer = GoogleFlightsSigner(
            sign_func=lambda *args: [],
            clock=self.clock,
        )
        session = parse_page_session(
            make_search_html(), ds_token="tok", fetched_at=self.now
        )
        signer.store_session(session)
        self.now += 600.0
        self.assertIs(signer.get_session(), session)
        self.now += 0.1
        self.assertIsNone(signer.get_session())

    def test_signer_wraps_failures_and_validates_results(self) -> None:
        session = parse_page_session(make_search_html(), ds_token="tok")

        def failing(*args):
            raise RuntimeError("browser unavailable")

        signer = GoogleFlightsSigner(sign_func=failing, clock=self.clock)
        with self.assertRaises(GoogleFlightsSigningError) as raised:
            signer.sign(
                session,
                [("initial", "freq")],
                page_url="https://www.google.com/a",
                timeout_seconds=1.0,
            )
        self.assertIn("browser unavailable", str(raised.exception))

        for result in (
            [SimpleNamespace(name="other", header="h")],
            [SimpleNamespace(name="initial", header="")],
            [SimpleNamespace(name="initial")],
        ):
            signer = GoogleFlightsSigner(
                sign_func=lambda *args, _result=result: _result,
                clock=self.clock,
            )
            with self.assertRaises(GoogleFlightsSigningError):
                signer.sign(
                    session,
                    [("initial", "freq")],
                    page_url="https://www.google.com/a",
                    timeout_seconds=1.0,
                )

    def test_default_signer_uses_browser_offline_signing(self) -> None:
        session = parse_page_session(
            make_search_html(), ds_token="tok", fetched_at=self.now
        )
        with patch(
            "travelbot.google_flights_browser.sign_freqs_with_browser",
            return_value=[SimpleNamespace(name="initial", header="h-browser")],
        ) as sign_func:
            signer = GoogleFlightsSigner(clock=self.clock)
            headers = signer.sign(
                session,
                [("initial", "freq")],
                page_url="https://www.google.com/a",
                timeout_seconds=3.0,
            )
        self.assertEqual(headers, {"initial": "h-browser"})
        sign_func.assert_called_once()
        args = sign_func.call_args
        self.assertEqual(args.args[0], session.html)
        self.assertEqual(args.args[1], "https://www.google.com/a")
        self.assertEqual(args.args[2], session.mns_ubf)
        self.assertEqual(args.args[3], [("initial", "freq")])
        self.assertEqual(args.kwargs["timeout_seconds"], 3.0)


if __name__ == "__main__":
    unittest.main()
