"""Unit tests for the signed pure-HTTP Google Flights transport and fallback."""

from __future__ import annotations

import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from tests.helpers import NOW
from tests.test_google_flights_provider import (
    ERROR_FRAME,
    make_payload,
    make_raw_flight,
    make_raw_segment,
    make_rpc_response,
)
from travelbot.google_flights_provider import (
    GoogleFlightsHttpTransport,
    GoogleFlightsPage,
    GoogleFlightsProvider,
    GoogleFlightsSourceError,
    _LoadMoreWithoutBatch,
    _SignatureRejected,
    build_query,
)
from travelbot.google_flights_signing import (
    GoogleFlightsSigner,
    GoogleFlightsSigningError,
)
from travelbot.models import SearchCriteria

CRITERIA = SearchCriteria(
    origin="TPE",
    destination="FCO",
    date_start=date(2027, 7, 5),
    date_end=date(2027, 7, 15),
    airlines=(),
)
METADATA = (("TK", "土耳其航空"), ("EK", "阿聯酋航空"), ("CI", "中華航空"))


def make_flight(code: str, name: str, *, price_time=("21", "15")) -> list[object]:
    departure = (21, 15)
    arrival = (8, 55)
    if price_time == ("01", "30"):
        departure = (1, 30)
        arrival = (13, 25)
    return make_raw_flight(
        [
            make_raw_segment(
                from_code="TPE",
                to_code="FCO",
                date_tuple=(2027, 7, 5),
                departure_time=departure,
                arrival_time=arrival,
                duration=1060,
                marketing=None,
                operating=(code, name),
            )
        ],
        type_code=code,
        airline_names=(name,),
    )


def make_unique_ek_payload(index: int, price: int) -> list[object]:
    hour = index + 1
    flight = make_raw_flight(
        [
            make_raw_segment(
                from_code="TPE",
                to_code="FCO",
                date_tuple=(2027, 7, 5),
                departure_time=(hour, 0),
                arrival_time=(hour + 2, 0),
                duration=1060,
                marketing=None,
                operating=("EK", "阿聯酋航空"),
            )
        ],
        type_code="EK",
        airline_names=("阿聯酋航空",),
    )
    return make_payload(
        payload3=[(flight, price)], metadata_airlines=METADATA
    )


def make_page_html(
    *,
    token: str = "ds-token",
    f_sid: str = "-773902021903484408",
    bl: str = "boq_travel-frontend-flights-ui_20261218.01_p0",
    mns_ubf: str = "%.@.[\"program\",null,\"token\"]",
    payload: object | None = None,
    script_body: str | None = None,
    wiz_raw: str | None = None,
    extra_head: str = "",
    script_class: str = "ds:1",
) -> str:
    wiz = {
        "FdrFJe": f_sid,
        "cfb2h": bl,
        "mnsUbf": mns_ubf,
    }
    if payload is None:
        payload = make_payload(
            payload3=[(make_flight("CI", "中華航空"), 46851)],
            metadata_airlines=METADATA,
        )
        payload[0] = [None, None, None, None, token]
    if script_body is None:
        script_body = "data:" + json.dumps(payload, ensure_ascii=False) + ", x"
    wiz_text = (
        wiz_raw
        if wiz_raw is not None
        else "window.WIZ_global_data = " + json.dumps(wiz, ensure_ascii=False) + ";"
    )
    return (
        "<html><head><script>"
        + wiz_text
        + "</script>"
        + extra_head
        + f'<script class="{script_class}">'
        + script_body
        + "</script></head><body>找不到任何結果</body></html>"
    )


def make_finish_response() -> str:
    return (
        ")]}'\n\n"
        + json.dumps([["wrb.fr", None, None, None, None, [9]]])
        + "\n"
        + json.dumps([["e", 4, None, None, 0]])
        + "\n"
    )


def make_other_error_response() -> str:
    return (
        ")]}'\n\n"
        + json.dumps(
            [
                [
                    "wrb.fr",
                    None,
                    None,
                    None,
                    None,
                    [
                        7,
                        None,
                        [
                            [
                                "type.googleapis.com/travel.frontend.flights.ErrorResponse",
                                [],
                            ]
                        ],
                    ],
                ]
            ]
        )
        + "\n"
        + json.dumps([["e", 4, None, None, 0]])
        + "\n"
    )


def make_response(
    text: str, *, status: int = 200, url: str | None = None
) -> httpx.Response:
    request = (
        httpx.Request("GET", url)
        if url is not None
        else httpx.Request("POST", "https://www.google.com/_/FlightsFrontendUi/data/x")
    )
    return httpx.Response(status, text=text, request=request)


class FakeHttpClient:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.gets: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict]] = []
        self.closed = False

    def _next(self, entry: object) -> object:
        if isinstance(entry, BaseException):
            raise entry
        return entry

    def get(self, url: str, **kwargs):
        self.gets.append((url, kwargs))
        return self._next(self.responses.pop(0))

    def post(self, url: str, **kwargs):
        self.posts.append((url, kwargs))
        return self._next(self.responses.pop(0))

    def close(self) -> None:
        self.closed = True


class RecordingSigner:
    """Real signer cache + controllable fake offline signer."""

    def __init__(
        self,
        *,
        fail_times: int = 0,
        error: Exception | None = None,
        clock=None,
    ) -> None:
        self.fail_times = fail_times
        self.error = error
        self.calls: list[tuple[str, str, list[tuple[str, str]]]] = []
        self.counter = 0

        def sign_func(html, page_url, mns_ubf, cases, timeout):
            self.calls.append((html, page_url, list(cases)))
            if self.fail_times > 0:
                self.fail_times -= 1
                raise self.error or RuntimeError("signer failed")
            self.counter += 1
            return [
                SimpleNamespace(
                    name=name,
                    header=f"header-{name}-{self.counter}-{len(html)}",
                )
                for name, _ in cases
            ]

        signer_kwargs = {"sign_func": sign_func}
        if clock is not None:
            signer_kwargs["clock"] = clock
        self.signer = GoogleFlightsSigner(**signer_kwargs)

    def __getattr__(self, item):
        return getattr(self.signer, item)


class TransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.query = build_query(
            CRITERIA, date(2027, 7, 5), date(2027, 7, 15), max_stops=1
        )

    def make_transport(
        self,
        *,
        responses: list[object],
        signer: RecordingSigner | None = None,
        fallback=None,
        clock=None,
    ):
        client = FakeHttpClient(responses)
        fake_signer = signer or RecordingSigner(clock=clock)
        fallback_calls: list[tuple[object, float]] = []

        def fallback_fetch(query, remaining):
            fallback_calls.append((query, remaining))
            if fallback is not None:
                return fallback(query, remaining)
            payload = make_payload(
                payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
                metadata_airlines=METADATA,
            )
            return GoogleFlightsPage(
                html="", rpc_responses=(make_rpc_response([payload]),)
            )

        transport = GoogleFlightsHttpTransport(
            signer=fake_signer.signer,
            fallback_fetch=fallback_fetch,
            http_client=client,
            clock=clock,
        )
        return transport, client, fake_signer, fallback_calls

    def test_AC1_AC2_signing_http_full_results_without_browser_fallback(self) -> None:
        html = make_page_html()
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        loadmore_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        second_loadmore_payload = make_payload(
            payload3=[(make_flight("CI", "中華航空"), 46851)],
            metadata_airlines=METADATA,
        )
        transport, client, signer, fallback_calls = self.make_transport(
            responses=[
                make_response(html, url=self.query.url()),
                make_response(make_rpc_response([initial_payload])),
                make_response(make_rpc_response([loadmore_payload])),
                make_response(make_rpc_response([second_loadmore_payload])),
                make_response(make_finish_response()),
            ]
        )
        provider = GoogleFlightsProvider(
            transport=transport,
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=1,
        )
        import asyncio

        with self.assertLogs("travelbot.google_flights_provider", level="INFO") as logs:
            results = asyncio.run(
                provider.search(CRITERIA, now=NOW, max_stops=1)
            )
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(
            [offer.total_price_twd for offer in results[0].offers],
            [35593, 38386, 46851],
        )
        self.assertEqual(
            [offer.airline_code for offer in results[0].offers],
            ["TK", "EK", "CI"],
        )
        self.assertTrue(all(offer.source == "Google Flights" for offer in results[0].offers))
        self.assertEqual(fallback_calls, [])
        self.assertEqual(len(signer.calls), 1)
        self.assertEqual(
            [name for name, _ in signer.calls[0][2]],
            ["initial", "loadmore"],
        )
        self.assertEqual(len(client.gets), 1)
        self.assertEqual(client.gets[0][0], self.query.url())
        self.assertEqual(len(client.posts), 4)
        post_url, post_kwargs = client.posts[0]
        self.assertIn("f.sid=-773902021903484408", post_url)
        self.assertIn("bl=boq_travel-frontend-flights-ui_20261218.01_p0", post_url)
        self.assertIn("_reqid=100001", post_url)
        headers = post_kwargs["headers"]
        self.assertTrue(headers["x-goog-batchexecute-bgr"].startswith("header-initial-"))
        self.assertEqual(
            headers["x-goog-ext-259736195-jspb"],
            '["zh-TW","TW","TWD",1,null,[-480],null,null,7,[]]',
        )
        body = post_kwargs["content"].decode("utf-8")
        self.assertTrue(body.startswith("f.req="))
        self.assertTrue(body.endswith("&"))
        self.assertIn("_reqid=100002", client.posts[1][0])
        self.assertIn("_reqid=100004", client.posts[3][0])
        joined = "\n".join(logs.output)
        self.assertIn("transport=signing_http", joined)
        self.assertNotIn("x-goog-batchexecute-bgr", joined)
        self.assertNotIn("header-initial-", joined)

    def test_AC5_no_results_structural_html_without_signer_or_fallback(self) -> None:
        for script_body in (
            "data:null, x",
            "data:null, errorHasStatus: true, sideChannel: {}",
        ):
            with self.subTest(script_body=script_body):
                html = make_page_html(script_body=script_body)
                transport, client, signer, fallback_calls = self.make_transport(
                    responses=[make_response(html, url=self.query.url())]
                )
                page = transport.fetch(self.query, timeout_seconds=5.0)
                self.assertTrue(page.no_results)
                self.assertEqual(page.rpc_responses, ())
                self.assertEqual(client.posts, [])
                self.assertEqual(signer.calls, [])
                self.assertEqual(fallback_calls, [])

    def test_AC3_hidden_no_results_text_in_html_does_not_override_structural_results(self) -> None:
        html = make_page_html()  # includes hidden "找不到任何結果" text
        initial_payload = make_payload(
            payload3=[(make_flight("CI", "中華航空"), 46851)],
            metadata_airlines=METADATA,
        )
        loadmore_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        transport, _client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(html, url=self.query.url()),
                make_response(make_rpc_response([initial_payload])),
                make_response(make_rpc_response([loadmore_payload])),
                make_response(make_finish_response()),
            ]
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertFalse(page.no_results)
        self.assertEqual(len(page.rpc_responses), 2)
        self.assertEqual(fallback_calls, [])

    def test_AC3_get_and_rpc_errors_are_retryable_errors_without_fallback(self) -> None:
        cases = [
            (
                "http-500",
                [make_response("error", status=500, url="https://www.google.com/travel/flights")],
                "HTTP 500",
            ),
            (
                "sgsync",
                [
                    make_response(
                        "<html>ok</html>",
                        url="https://www.google.com/sgsync?continue=x",
                    )
                ],
                "unusual-traffic",
            ),
            (
                "verifying",
                [
                    make_response(
                        "<html>Verifying...</html>",
                        url="https://www.google.com/travel/flights/search",
                    )
                ],
                "verification page",
            ),
            (
                "missing-ds1",
                [
                    make_response(
                        "<html><script>window.WIZ_global_data = {}</script></html>",
                        url="https://www.google.com/travel/flights/search",
                    )
                ],
                "no result payload",
            ),
        ]
        for label, responses, expected in cases:
            with self.subTest(label=label):
                transport, _client, signer, fallback_calls = self.make_transport(
                    responses=responses
                )
                with self.assertRaises(GoogleFlightsSourceError) as raised:
                    transport.fetch(self.query, timeout_seconds=5.0)
                self.assertIn(expected, str(raised.exception))
                self.assertEqual(fallback_calls, [])
                self.assertEqual(signer.calls, [])

    def test_AC3_rpc_empty_valid_payload_is_no_results_not_fallback(self) -> None:
        empty_payload = make_payload(metadata_airlines=METADATA)
        transport, _client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response(make_rpc_response([empty_payload])),
            ]
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertFalse(page.no_results)
        self.assertEqual(len(page.rpc_responses), 1)
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: page,
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=1,
        )
        import asyncio

        results = asyncio.run(provider.search(CRITERIA, now=NOW, max_stops=1))
        self.assertEqual(results[0].status, "no_results")
        self.assertEqual(fallback_calls, [])

    def test_AC3_other_rpc_errors_are_errors_not_fallback(self) -> None:
        other_error = make_other_error_response()
        empty_response = make_rpc_response([], include_end=False)
        malformed = "not-json"
        for label, rpc_text in (
            ("other-error", other_error),
            ("empty", empty_response),
            ("malformed", malformed),
        ):
            with self.subTest(label=label):
                transport, _client, _signer, fallback_calls = self.make_transport(
                    responses=[
                        make_response(make_page_html(), url=self.query.url()),
                        make_response(rpc_text),
                    ]
                )
                with self.assertRaises(GoogleFlightsSourceError):
                    transport.fetch(self.query, timeout_seconds=5.0)
                self.assertEqual(fallback_calls, [])

    def test_AC3_rpc_http_500_is_error_without_fallback(self) -> None:
        transport, _client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response("error", status=500),
            ]
        )
        with self.assertRaises(GoogleFlightsSourceError) as raised:
            transport.fetch(self.query, timeout_seconds=5.0)
        self.assertIn("HTTP 500", str(raised.exception))
        self.assertEqual(fallback_calls, [])

    def test_AC4_signature_code13_refreshes_once_then_succeeds_over_http(self) -> None:
        payload = make_payload(
            payload3=[(make_flight("CI", "中華航空"), 46851)],
            metadata_airlines=METADATA,
        )
        loadmore_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        transport, client, signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([payload])),
                make_response(make_rpc_response([loadmore_payload])),
                make_response(make_finish_response()),
            ]
        )
        with self.assertLogs("travelbot.google_flights_provider", level="INFO") as logs:
            page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 2)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(client.posts), 4)
        self.assertEqual(fallback_calls, [])
        joined = "\n".join(logs.output)
        self.assertIn("refreshing signature after code 13 rejection", joined)
        self.assertIn("transport=signing_http", joined)

    def test_AC4_signature_code13_twice_falls_back_to_playwright(self) -> None:
        transport, client, signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
            ]
        )
        with self.assertLogs("travelbot.google_flights_provider", level="INFO") as logs:
            page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(fallback_calls), 1)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(client.posts), 2)
        self.assertFalse(page.no_results)
        joined = "\n".join(logs.output)
        self.assertIn("transport=playwright_fallback reason=signature_rejected_code13", joined)
        self.assertNotIn("header-initial-", joined)

    def test_AC4_load_more_code13_refreshes_and_restarts_from_initial(self) -> None:
        payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        loadmore_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        transport, client, signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_rpc_response([payload])),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([payload])),
                make_response(make_rpc_response([loadmore_payload])),
                make_response(make_finish_response()),
            ]
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 2)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(client.posts), 5)
        self.assertEqual(fallback_calls, [])

    def test_AC4_AC6_signer_failure_refreshes_once_then_falls_back(self) -> None:
        signer = RecordingSigner(fail_times=2, error=RuntimeError("VM kaput"))
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
            ],
            signer=signer,
        )
        with self.assertLogs("travelbot.google_flights_provider", level="INFO") as logs:
            page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(len(client.posts), 0)
        self.assertEqual(len(fallback_calls), 1)
        self.assertFalse(page.no_results)
        joined = "\n".join(logs.output)
        self.assertIn("reason=signer_unavailable", joined)

    def test_AC5_AC7_first_load_more_finish_falls_back(self) -> None:
        payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        transport, _client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response(make_rpc_response([payload])),
                make_response(make_finish_response()),
            ]
        )
        with self.assertLogs("travelbot.google_flights_provider", level="INFO") as logs:
            page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(fallback_calls), 1)
        self.assertFalse(page.no_results)
        joined = "\n".join(logs.output)
        self.assertIn("reason=load_more_finished_without_batch", joined)

    def test_AC7_load_more_failure_discards_partial_results(self) -> None:
        payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        for label, second_response in (
            ("malformed", make_response("broken")),
            ("http-500", make_response("error", status=500)),
            ("other-error", make_response(make_other_error_response())),
        ):
            with self.subTest(label=label):
                transport, _client, _signer, fallback_calls = self.make_transport(
                    responses=[
                        make_response(make_page_html(), url=self.query.url()),
                        make_response(make_rpc_response([payload])),
                        second_response,
                    ]
                )
                with self.assertRaises(GoogleFlightsSourceError):
                    transport.fetch(self.query, timeout_seconds=5.0)
                self.assertEqual(fallback_calls, [])

    def test_AC7_max_load_more_batches_without_finish_is_error(self) -> None:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        responses = [make_response(make_page_html(), url=self.query.url())]
        responses.append(make_response(make_rpc_response([initial_payload])))
        for index in range(7):
            payload = make_unique_ek_payload(index, 38000 + index)
            responses.append(make_response(make_rpc_response([payload])))
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=responses
        )
        with self.assertRaises(GoogleFlightsSourceError) as raised:
            transport.fetch(self.query, timeout_seconds=5.0)
        self.assertIn("more results", str(raised.exception))
        self.assertEqual(fallback_calls, [])
        # initial + 6 accepted load-more batches + the 7th new-batch probe
        self.assertEqual(len(client.posts), 8)

    def test_AC2_six_new_batches_then_finish_probe_ends_normally(self) -> None:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        responses = [make_response(make_page_html(), url=self.query.url())]
        responses.append(make_response(make_rpc_response([initial_payload])))
        for index in range(6):
            payload = make_unique_ek_payload(index, 38000 + index)
            responses.append(make_response(make_rpc_response([payload])))
        responses.append(make_response(make_finish_response()))
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=responses
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 7)
        self.assertEqual(fallback_calls, [])
        self.assertEqual(len(client.posts), 8)

    def test_AC2_six_new_batches_then_duplicate_probe_ends_normally(self) -> None:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        responses = [make_response(make_page_html(), url=self.query.url())]
        responses.append(make_response(make_rpc_response([initial_payload])))
        last_payload = None
        for index in range(6):
            last_payload = make_unique_ek_payload(index, 38000 + index)
            responses.append(make_response(make_rpc_response([last_payload])))
        responses.append(make_response(make_rpc_response([last_payload])))
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=responses
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 7)
        self.assertEqual(fallback_calls, [])
        self.assertEqual(len(client.posts), 8)

    def test_AC2_duplicate_load_more_batch_ends_normally_without_extra_response(self) -> None:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        new_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        duplicate_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response(make_rpc_response([initial_payload])),
                make_response(make_rpc_response([new_payload])),
                make_response(make_rpc_response([duplicate_payload])),
            ]
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 2)
        self.assertEqual(fallback_calls, [])
        self.assertEqual(len(client.posts), 3)
        provider = GoogleFlightsProvider(
            fetch_page=lambda _: page,
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=1,
        )
        import asyncio

        results = asyncio.run(provider.search(CRITERIA, now=NOW, max_stops=1))
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(
            [offer.total_price_twd for offer in results[0].offers],
            [35593, 38386],
        )

    def test_AC2_duplicate_itinerary_with_price_update_ends_normally(self) -> None:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        updated_price_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35999)],
            metadata_airlines=METADATA,
        )
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response(make_rpc_response([initial_payload])),
                make_response(make_rpc_response([updated_price_payload])),
            ]
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 1)
        self.assertEqual(fallback_calls, [])
        self.assertEqual(len(client.posts), 2)

    def test_AC2_first_load_more_duplicate_batch_ends_normally(self) -> None:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        duplicate_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response(make_rpc_response([initial_payload])),
                make_response(make_rpc_response([duplicate_payload])),
            ]
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 1)
        self.assertEqual(fallback_calls, [])
        self.assertEqual(len(client.posts), 2)

    def test_AC6_fallback_failure_becomes_retryable_error(self) -> None:
        def failing_fallback(query, remaining):
            raise RuntimeError("playwright browser missing")

        transport, _client, _signer, _fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
            ],
            fallback=failing_fallback,
        )
        with self.assertRaises(GoogleFlightsSourceError) as raised:
            transport.fetch(self.query, timeout_seconds=5.0)
        self.assertIn("playwright browser missing", str(raised.exception))

    def test_AC7_timeouts_are_readable_errors_not_no_results(self) -> None:
        for exc in (
            httpx.ReadTimeout("timeout"),
            httpx.ConnectTimeout("connect timeout"),
        ):
            with self.subTest(exc=type(exc).__name__):
                transport, _client, _signer, fallback_calls = self.make_transport(
                    responses=[exc]
                )
                with self.assertRaises(TimeoutError) as raised:
                    transport.fetch(self.query, timeout_seconds=5.0)
                self.assertIn("逾時", str(raised.exception))
                self.assertEqual(fallback_calls, [])

    def test_AC7_deadline_expired_before_fallback_is_timeout(self) -> None:
        now = [100.0]
        signer = RecordingSigner()

        def fallback(query, remaining):
            raise AssertionError("fallback should not run after deadline")

        client = FakeHttpClient(
            [
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
            ]
        )

        def post_advancing_clock(url, **kwargs):
            response = client._next(client.responses.pop(0))
            now[0] += 60.0
            return response

        client.post = post_advancing_clock  # type: ignore[method-assign]
        transport = GoogleFlightsHttpTransport(
            signer=signer.signer,
            fallback_fetch=fallback,
            http_client=client,
            clock=lambda: now[0],
        )
        with self.assertRaises(TimeoutError) as raised:
            transport.fetch(self.query, timeout_seconds=5.0)
        self.assertIn("逾時", str(raised.exception))

    def test_AC4_logs_do_not_leak_signature_headers(self) -> None:
        transport, _client, _signer, _fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
            ]
        )
        with self.assertLogs("travelbot.google_flights_provider", level="INFO") as logs:
            transport.fetch(self.query, timeout_seconds=5.0)
        joined = "\n".join(logs.output)
        self.assertNotIn("header-", joined)
        self.assertNotIn("x-goog-batchexecute-bgr", joined)

    def test_AC3_close_closes_http_client(self) -> None:
        transport, client, _signer, _fallback_calls = self.make_transport(
            responses=[make_response("ok", status=500)]
        )
        transport.close()
        self.assertTrue(client.closed)
        transport.close()  # idempotent

    def test_AC6_provider_close_closes_transport(self) -> None:
        transport, client, _signer, _fallback_calls = self.make_transport(
            responses=[make_response("ok", status=500)]
        )
        provider = GoogleFlightsProvider(transport=transport)
        import asyncio

        asyncio.run(provider.close())
        self.assertTrue(client.closed)

    def _search_responses(
        self, *, f_sid: str = "-773902021903484408", include_get: bool = True
    ) -> list[httpx.Response]:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        loadmore_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        responses: list[httpx.Response] = []
        if include_get:
            responses.append(
                make_response(
                    make_page_html(f_sid=f_sid), url=self.query.url()
                )
            )
        responses.extend(
            [
                make_response(make_rpc_response([initial_payload])),
                make_response(make_rpc_response([loadmore_payload])),
                make_response(make_finish_response()),
            ]
        )
        return responses

    def test_AC1_AC3_same_query_reuses_session_and_signature_cache(self) -> None:
        transport, client, signer, fallback_calls = self.make_transport(
            responses=self._search_responses()
            + self._search_responses(include_get=False)
        )
        first = transport.fetch(self.query, timeout_seconds=5.0)
        second = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(first.rpc_responses), 2)
        self.assertEqual(len(second.rpc_responses), 2)
        self.assertEqual(len(client.gets), 1, "cached session must skip GET")
        self.assertEqual(
            len(signer.calls), 1, "same f.req must reuse cached signatures"
        )
        self.assertEqual(len(client.posts), 6)
        self.assertEqual(fallback_calls, [])

    def test_AC1_AC3_different_query_reuses_session_but_resigns_body(self) -> None:
        transport, client, signer, fallback_calls = self.make_transport(
            responses=self._search_responses()
            + self._search_responses(include_get=False)
        )
        transport.fetch(self.query, timeout_seconds=5.0)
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
        transport.fetch(other_query, timeout_seconds=5.0)
        self.assertEqual(len(client.gets), 1, "session reused across queries")
        self.assertEqual(len(signer.calls), 2)
        first_body = signer.calls[0][2]
        second_body = signer.calls[1][2]
        self.assertNotEqual(
            [freq for _, freq in first_body],
            [freq for _, freq in second_body],
        )
        self.assertNotEqual(
            client.posts[0][1]["headers"]["x-goog-batchexecute-bgr"],
            client.posts[3][1]["headers"]["x-goog-batchexecute-bgr"],
        )
        self.assertEqual(fallback_calls, [])

    def test_AC3_session_ttl_expiry_refetches_page_and_resigns(self) -> None:
        now = [100.0]
        clock = lambda: now[0]
        transport, client, signer, fallback_calls = self.make_transport(
            responses=self._search_responses()
            + self._search_responses(f_sid="222", include_get=True),
            clock=clock,
        )
        transport.fetch(self.query, timeout_seconds=700.0)
        now[0] += 601.0
        transport.fetch(self.query, timeout_seconds=700.0)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(fallback_calls, [])

    def test_AC4_other_rpc_error_invalidates_cached_session(self) -> None:
        transport, client, signer, fallback_calls = self.make_transport(
            responses=self._search_responses()
            + [make_response(make_other_error_response())]
            + self._search_responses(f_sid="222", include_get=True)
        )
        transport.fetch(self.query, timeout_seconds=5.0)
        with self.assertRaises(GoogleFlightsSourceError):
            transport.fetch(self.query, timeout_seconds=5.0)
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertEqual(len(page.rpc_responses), 2)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(fallback_calls, [])

    def test_AC4_metadata_or_token_failure_falls_back_to_playwright(self) -> None:
        cases = [
            ("missing-mns", make_page_html(mns_ubf="")),
            ("malformed-wiz", make_page_html(wiz_raw="window.WIZ_global_data = {broken;")),
            (
                "missing-token",
                make_page_html(
                    payload=self._payload_without_token(),
                ),
            ),
        ]
        for label, html in cases:
            with self.subTest(label=label):
                transport, client, signer, fallback_calls = self.make_transport(
                    responses=[
                        make_response(html, url=self.query.url()),
                        make_response(html, url=self.query.url()),
                    ]
                )
                with self.assertLogs(
                    "travelbot.google_flights_provider", level="INFO"
                ) as logs:
                    page = transport.fetch(self.query, timeout_seconds=5.0)
                self.assertFalse(page.no_results)
                self.assertEqual(len(fallback_calls), 1)
                self.assertEqual(signer.calls, [])
                self.assertEqual(len(client.posts), 0)
                self.assertEqual(len(client.gets), 2)
                self.assertIn("reason=signer_unavailable", "\n".join(logs.output))

    @staticmethod
    def _payload_without_token() -> list[object]:
        payload = make_payload(
            payload3=[(make_flight("CI", "中華航空"), 46851)],
            metadata_airlines=METADATA,
        )
        payload[0] = None
        return payload

    def test_AC3_extra_script_class_and_embedded_sgsync_text_are_valid(self) -> None:
        html = make_page_html(
            script_class="ds:1 extra",
            extra_head='<script>var template = "sgsync Verifying...";</script>',
        )
        transport, _client, _signer, fallback_calls = self.make_transport(
            responses=self._search_responses_with_html(html)
        )
        page = transport.fetch(self.query, timeout_seconds=5.0)
        self.assertFalse(page.no_results)
        self.assertEqual(len(page.rpc_responses), 2)
        self.assertEqual(fallback_calls, [])

    def _search_responses_with_html(
        self, html: str
    ) -> list[httpx.Response]:
        initial_payload = make_payload(
            payload3=[(make_flight("TK", "土耳其航空"), 35593)],
            metadata_airlines=METADATA,
        )
        loadmore_payload = make_payload(
            payload3=[(make_flight("EK", "阿聯酋航空", price_time=("01", "30")), 38386)],
            metadata_airlines=METADATA,
        )
        return [
            make_response(html, url=self.query.url()),
            make_response(make_rpc_response([initial_payload])),
            make_response(make_rpc_response([loadmore_payload])),
            make_response(make_finish_response()),
        ]

    def test_AC4_AC7_fallback_runs_at_most_once_per_provider_search(self) -> None:
        def failing_fallback(query, remaining):
            raise RuntimeError("browser unavailable")

        signer = RecordingSigner(fail_times=4, error=RuntimeError("VM failed"))
        transport, client, _signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
            ],
            signer=signer,
            fallback=failing_fallback,
        )
        provider = GoogleFlightsProvider(
            transport=transport,
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        import asyncio

        results = asyncio.run(provider.search(CRITERIA, now=NOW, max_stops=1))
        self.assertEqual(results[0].status, "error")
        self.assertEqual(len(fallback_calls), 1)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(client.posts), 0)
        self.assertIn("browser unavailable", results[0].error_message or "")

    def test_AC4_AC7_code13_fallback_failure_does_not_retry_second_attempt(
        self,
    ) -> None:
        def failing_fallback(query, remaining):
            raise GoogleFlightsSourceError("fallback browser failed")

        transport, client, signer, fallback_calls = self.make_transport(
            responses=[
                make_response(make_page_html(f_sid="111"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
                make_response(make_page_html(f_sid="222"), url=self.query.url()),
                make_response(make_rpc_response([ERROR_FRAME])),
            ],
            fallback=failing_fallback,
        )
        provider = GoogleFlightsProvider(
            transport=transport,
            request_interval_seconds=0,
            retry_delay_seconds=0,
            max_attempts=2,
        )
        import asyncio

        results = asyncio.run(provider.search(CRITERIA, now=NOW, max_stops=1))
        self.assertEqual(results[0].status, "error")
        self.assertEqual(len(fallback_calls), 1)
        self.assertEqual(len(signer.calls), 2)
        self.assertEqual(len(client.gets), 2)
        self.assertEqual(len(client.posts), 2)
        self.assertIn("fallback browser failed", results[0].error_message or "")


class RpcInspectTests(unittest.TestCase):
    def test_code13_signature_rejected_vs_other_error_vs_finish(self) -> None:
        from travelbot.google_flights_provider import _inspect_rpc_response

        with self.assertRaises(_SignatureRejected):
            _inspect_rpc_response(make_rpc_response([ERROR_FRAME]))
        with self.assertRaises(GoogleFlightsSourceError) as raised:
            _inspect_rpc_response(make_other_error_response())
        self.assertNotIsInstance(raised.exception, _SignatureRejected)
        with self.assertRaises(GoogleFlightsSourceError):
            _inspect_rpc_response(make_finish_response())


if __name__ == "__main__":
    unittest.main()
