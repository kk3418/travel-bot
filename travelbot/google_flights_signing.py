"""Google Flights page-session parsing, RPC request building and signing cache.

Google Flights' internal ``GetShoppingResults`` RPC requires a
``x-goog-batchexecute-bgr`` header produced by the search page's obfuscated
``ridgeslice`` challenge VM.  The header is bound to the request body
(``f.req``), while a fetched page session (``f.sid`` / challenge / token) can
be reused across queries for a short time.  This module parses that session
from the search HTML, builds the initial and load-more request bodies, and
caches signatures per ``(f.sid, sha256(f.req))``.

No browser is imported or launched here directly; actual offline signing is
performed by ``google_flights_browser.sign_freqs_with_browser`` (lazily
imported) or an injected callable in tests.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .google_flights_query import GoogleFlightsQuery

DEFAULT_SESSION_TTL_SECONDS = 300.0
DEFAULT_SIGNATURE_TTL_SECONDS = 300.0
WIZ_GLOBAL_DATA_MARKER = "window.WIZ_global_data"
DEFAULT_HTTP_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)


class GoogleFlightsSigningError(RuntimeError):
    """A Google Flights session/signature could not be produced or reused."""


@dataclass(frozen=True)
class GoogleFlightsSession:
    """A fetched Google Flights search page session used for RPC signing."""

    html: str
    f_sid: str
    bl: str
    mns_ubf: str
    ds_token: str
    fetched_at: float


SignFreqs = Callable[
    [str, str, str, list[tuple[str, str]], float],
    Iterable[Any],
]


def extract_wiz_global_data(html: str) -> dict[str, Any]:
    """Extract the JSON ``window.WIZ_global_data`` object from a search page."""
    marker_index = html.find(WIZ_GLOBAL_DATA_MARKER)
    if marker_index == -1:
        raise GoogleFlightsSigningError(
            "Google Flights page is missing its session metadata."
        )
    brace_start = html.find("{", marker_index + len(WIZ_GLOBAL_DATA_MARKER))
    if brace_start == -1:
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is malformed."
        )
    depth = 0
    in_string = False
    escaped = False
    end_index = -1
    for index in range(brace_start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end_index = index + 1
                break
    if end_index == -1:
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is malformed."
        )
    try:
        data = json.loads(html[brace_start:end_index])
    except json.JSONDecodeError as error:
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is malformed."
        ) from error
    if not isinstance(data, dict):
        raise GoogleFlightsSigningError(
            "Google Flights session metadata has an unexpected shape."
        )
    return data


def extract_ds1_token(payload: Any) -> str:
    """Return the initial RPC token stored in the decoded ``ds:1`` payload."""
    if not isinstance(payload, list) or not payload:
        raise GoogleFlightsSigningError(
            "Google Flights page payload is missing its session token."
        )
    entry = payload[0]
    if not isinstance(entry, list) or len(entry) <= 4:
        raise GoogleFlightsSigningError(
            "Google Flights page payload is missing its session token."
        )
    token = entry[4]
    if not isinstance(token, str) or not token.strip():
        raise GoogleFlightsSigningError(
            "Google Flights page payload is missing its session token."
        )
    return token


def parse_page_session(
    html: str,
    *,
    ds_token: str,
    fetched_at: float | None = None,
) -> GoogleFlightsSession:
    """Build a signing session from search page HTML and the ds:1 token."""
    if not isinstance(ds_token, str) or not ds_token.strip():
        raise GoogleFlightsSigningError(
            "Google Flights page payload is missing its session token."
        )
    wiz = extract_wiz_global_data(html)
    f_sid = wiz.get("FdrFJe")
    bl = wiz.get("cfb2h")
    mns_ubf = wiz.get("mnsUbf")
    if isinstance(f_sid, bool) or not isinstance(f_sid, (str, int)):
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is missing f.sid."
        )
    f_sid_text = str(f_sid).strip()
    if not f_sid_text:
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is missing f.sid."
        )
    if not isinstance(bl, str) or not bl.strip():
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is missing the RPC build label."
        )
    if not isinstance(mns_ubf, str) or not mns_ubf.strip():
        raise GoogleFlightsSigningError(
            "Google Flights session metadata is missing the challenge program."
        )
    return GoogleFlightsSession(
        html=html,
        f_sid=f_sid_text,
        bl=bl.strip(),
        mns_ubf=mns_ubf,
        ds_token=ds_token,
        fetched_at=time.monotonic() if fetched_at is None else fetched_at,
    )


def build_rpc_inner(
    query: GoogleFlightsQuery,
    token: str | None,
    *,
    load_more: bool = False,
) -> list[Any]:
    """Build the inner JSON request for ``GetShoppingResults``."""
    legs: list[list[Any]] = []
    for leg in query.legs:
        max_stops_code = 0 if leg.max_stops is None else leg.max_stops + 1
        legs.append(
            [
                [[[leg.from_airport, 0]]],
                [[[leg.to_airport, 0]]],
                None,
                max_stops_code,
                None,
                None,
                leg.date.isoformat(),
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                3,
            ]
        )
    return [
        [] if load_more else [None, None, None, token],
        [
            None,
            None,
            1,
            None,
            [],
            1,
            [1, 0, 0, 0],
            None,
            None,
            None,
            None,
            None,
            None,
            legs,
            None,
            None,
            None,
            1,
        ],
        0,
        1 if load_more else 0,
        0,
        1,
    ]


def build_rpc_freq(
    query: GoogleFlightsQuery,
    token: str | None,
    *,
    load_more: bool = False,
) -> str:
    """Serialize the ``f.req`` form value for ``GetShoppingResults``."""
    inner = build_rpc_inner(query, token, load_more=load_more)
    return json.dumps(
        [None, json.dumps(inner, ensure_ascii=False, separators=(",", ":"))],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _default_sign_freqs(
    html: str,
    page_url: str,
    mns_ubf: str,
    cases: list[tuple[str, str]],
    timeout_seconds: float,
) -> Iterable[Any]:
    from .google_flights_browser import sign_freqs_with_browser

    return sign_freqs_with_browser(
        html,
        page_url,
        mns_ubf,
        cases,
        timeout_seconds=timeout_seconds,
    )


class GoogleFlightsSigner:
    """Thread-safe page-session and per-request signature cache."""

    def __init__(
        self,
        *,
        sign_func: SignFreqs | None = None,
        clock: Callable[[], float] | None = None,
        session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        signature_ttl_seconds: float = DEFAULT_SIGNATURE_TTL_SECONDS,
    ) -> None:
        self._sign_func = sign_func or _default_sign_freqs
        self._clock = clock or time.monotonic
        self._session_ttl_seconds = max(0.0, session_ttl_seconds)
        self._signature_ttl_seconds = max(0.0, signature_ttl_seconds)
        self._lock = threading.RLock()
        self._session: GoogleFlightsSession | None = None
        self._signatures: dict[tuple[str, str], tuple[str, float]] = {}

    def get_session(self) -> GoogleFlightsSession | None:
        with self._lock:
            session = self._session
            if session is None:
                return None
            if self._clock() - session.fetched_at > self._session_ttl_seconds:
                self._session = None
                self._signatures.clear()
                return None
            return session

    def store_session(self, session: GoogleFlightsSession) -> None:
        with self._lock:
            if self._session is not None and self._session.f_sid != session.f_sid:
                self._signatures.clear()
            self._session = session

    def invalidate(self) -> None:
        with self._lock:
            self._session = None
            self._signatures.clear()

    def invalidate_signatures(self) -> None:
        with self._lock:
            self._signatures.clear()

    def sign(
        self,
        session: GoogleFlightsSession,
        cases: list[tuple[str, str]],
        *,
        page_url: str,
        timeout_seconds: float,
    ) -> dict[str, str]:
        if not cases:
            return {}
        now = self._clock()
        headers: dict[str, str] = {}
        missing: list[tuple[str, str]] = []
        with self._lock:
            for name, freq in cases:
                key = (session.f_sid, self._freq_hash(freq))
                cached = self._signatures.get(key)
                if (
                    cached is not None
                    and now - cached[1] <= self._signature_ttl_seconds
                ):
                    headers[name] = cached[0]
                else:
                    self._signatures.pop(key, None)
                    missing.append((name, freq))
        if not missing:
            return headers
        try:
            generated = list(
                self._sign_func(
                    session.html,
                    page_url,
                    session.mns_ubf,
                    missing,
                    timeout_seconds,
                )
            )
        except GoogleFlightsSigningError:
            raise
        except Exception as error:  # noqa: BLE001 - wrap browser/sign failures
            raise GoogleFlightsSigningError(
                f"Google Flights 簽章失敗：{error}"
            ) from error
        generated_by_name: dict[str, Any] = {}
        for item in generated:
            name = getattr(item, "name", None)
            if isinstance(name, str):
                generated_by_name[name] = item
        missing_names = {name for name, _ in missing}
        if set(generated_by_name) != missing_names:
            raise GoogleFlightsSigningError(
                "Google Flights 簽章失敗：回應缺少部分簽章。"
            )
        now = self._clock()
        with self._lock:
            for name, freq in missing:
                item = generated_by_name[name]
                header = getattr(item, "header", None)
                if not isinstance(header, str) or not header:
                    raise GoogleFlightsSigningError(
                        "Google Flights 簽章失敗：簽章格式無效。"
                    )
                key = (session.f_sid, self._freq_hash(freq))
                self._signatures[key] = (header, now)
                headers[name] = header
        return headers

    @staticmethod
    def _freq_hash(freq: str) -> str:
        return hashlib.sha256(freq.encode("utf-8")).hexdigest()
