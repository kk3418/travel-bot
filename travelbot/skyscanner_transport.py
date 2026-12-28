"""Pure-HTTP Skyscanner transport with 10-minute session reuse and fallback."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from .google_flights_signing import DEFAULT_HTTP_USER_AGENT
from .skyscanner_provider import (
    RADAR_SEARCH_PATH,
    SKYSCANNER_BASE_URL,
    SkyscannerBlocked,
    SkyscannerPage,
    SkyscannerQuery,
    SkyscannerSourceError,
    _SearchFetchState,
)

logger = logging.getLogger(__name__)

DEFAULT_SESSION_TTL_SECONDS = 600.0
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
_CHALLENGE_URL_MARKER = "/sttc/px/captcha-v2/"
_CHALLENGE_TEXT_MARKERS = (
    "Are you a person or a robot",
    "Please don’t take this personally",
    "Please don't take this personally",
    "unusual traffic",
)
_VIEW_ID_PATTERN = re.compile(r'"viewId"\s*:\s*"([^"]+)"')


@dataclass
class SkyscannerSession:
    fetched_at: float
    view_id: str
    entities: dict[str, str] = field(default_factory=dict)


def _remaining(deadline: float, clock: Callable[[], float]) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("Skyscanner 查詢逾時。")
    return remaining


def _fallback_failure_reason(error: Exception) -> str:
    text = str(error)
    lowered = text.casefold()
    if "captcha" in lowered or "反爬" in text:
        return "captcha"
    if isinstance(error, TimeoutError) or "逾時" in text or "timeout" in lowered:
        return "timeout"
    if (
        "chromium" in lowered
        or "playwright" in lowered
        or "executable" in lowered
    ):
        return "browser_unavailable"
    if "完整結果" in text or "invalid" in lowered:
        return "incomplete"
    return "fallback_failed"


def _extract_balanced_object(html: str, marker: str) -> dict[str, Any] | None:
    marker_index = html.find(marker)
    if marker_index == -1:
        return None
    brace_start = html.find("{", marker_index + len(marker))
    if brace_start == -1:
        return None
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
        return None
    try:
        parsed = json.loads(html[brace_start:end_index])
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_flight_search_config(html: str) -> dict[str, Any]:
    config = _extract_balanced_object(html, '"flightSearch":')
    if config is None:
        raise SkyscannerSourceError(
            "Skyscanner search page is missing flight metadata."
        )
    return config


def _entity_id(node: Any) -> str | None:
    if not isinstance(node, dict):
        return None
    raw = node.get("entityId")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _extract_view_id(html: str) -> str:
    match = _VIEW_ID_PATTERN.search(html)
    if match and match.group(1).strip():
        return match.group(1).strip()
    return str(uuid.uuid4())


def _is_challenge_html(html: str) -> bool:
    if _CHALLENGE_URL_MARKER in html:
        return True
    return any(marker in html for marker in _CHALLENGE_TEXT_MARKERS)


def _context_status(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    context = payload.get("context")
    if not isinstance(context, dict):
        return None
    status = context.get("status")
    return status if isinstance(status, str) else None


def _has_results_list(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    itineraries = payload.get("itineraries")
    return isinstance(itineraries, dict) and isinstance(
        itineraries.get("results"), list
    )


def _is_complete_payload(payload: Any) -> bool:
    return _context_status(payload) == "complete" and _has_results_list(payload)


def _is_blocked_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("reason") == "blocked":
        return True
    redirect = payload.get("redirect_to")
    if isinstance(redirect, str) and _CHALLENGE_URL_MARKER in redirect:
        return True
    return False


def _response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    return text if isinstance(text, str) else ""


def _response_json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


class SkyscannerHttpTransport:
    """Fetch complete Skyscanner results over HTTP, with one browser fallback."""

    def __init__(
        self,
        *,
        fallback_fetch: Callable[
            [SkyscannerQuery, float], SkyscannerPage
        ]
        | None = None,
        http_client: Any | None = None,
        client_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
        session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._clock = clock or time.monotonic
        self._fallback_fetch = fallback_fetch
        self._http_client = http_client
        self._client_factory = client_factory or self._default_client
        self._session_ttl = max(0.0, float(session_ttl_seconds))
        self._poll_interval = max(0.0, float(poll_interval_seconds))
        self._session: SkyscannerSession | None = None
        self._lock = threading.RLock()

    @staticmethod
    def _default_client() -> httpx.Client:
        return httpx.Client(
            follow_redirects=True,
            headers={
                "user-agent": DEFAULT_HTTP_USER_AGENT,
                "accept-language": "zh-TW,zh;q=0.9,en;q=0.8",
            },
        )

    def _client(self) -> Any:
        if self._http_client is None:
            self._http_client = self._client_factory()
        return self._http_client

    def close(self) -> None:
        client = self._http_client
        self._http_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def invalidate_session(self) -> None:
        with self._lock:
            self._session = None
            client = self._http_client
            if client is not None:
                cookies = getattr(client, "cookies", None)
                clear = getattr(cookies, "clear", None)
                if clear is not None:
                    try:
                        clear()
                    except Exception:
                        pass

    def _remaining(self, deadline: float) -> float:
        return _remaining(deadline, self._clock)

    def fetch(
        self,
        query: SkyscannerQuery,
        *,
        timeout_seconds: float = 30.0,
        state: _SearchFetchState | None = None,
    ) -> SkyscannerPage:
        if state is not None and state.fallback_attempted:
            raise SkyscannerSourceError(
                "Skyscanner fallback was already attempted for this search."
            )
        deadline = self._clock() + max(0.05, float(timeout_seconds))
        last_error: SkyscannerSourceError | None = None
        fallback_reason: str | None = None
        for refresh in range(2):
            try:
                payload = self._fetch_via_http(query, deadline)
                logger.info(
                    "Skyscanner transport=http %s->%s",
                    query.origin,
                    query.destination,
                )
                return SkyscannerPage(payload=payload)
            except SkyscannerBlocked as error:
                last_error = error
                self.invalidate_session()
                if refresh == 0:
                    logger.info(
                        "Skyscanner transport: refreshing session after blocked response"
                    )
                    continue
                fallback_reason = "blocked"
                break
        if fallback_reason is None:
            if last_error is not None:
                raise last_error
            raise SkyscannerSourceError("Skyscanner request failed.")
        return self._fallback_fetch_page(
            query, fallback_reason, deadline, state
        )

    def _fallback_fetch_page(
        self,
        query: SkyscannerQuery,
        reason: str,
        deadline: float,
        state: _SearchFetchState | None,
    ) -> SkyscannerPage:
        remaining = self._remaining(deadline)
        if state is not None:
            state.fallback_attempted = True
        logger.warning(
            "Skyscanner transport=playwright_fallback reason=%s",
            reason,
        )
        fallback = self._fallback_fetch
        if fallback is None:
            from .skyscanner_provider import _default_browser_fetch

            fallback = _default_browser_fetch
        try:
            page = fallback(query, remaining)
        except Exception as error:  # noqa: BLE001 - translate to search error
            logger.warning(
                "Skyscanner transport=playwright_fallback status=error reason=%s",
                _fallback_failure_reason(error),
            )
            if isinstance(error, SkyscannerSourceError):
                message = str(error).replace("Google Flights", "Skyscanner")
                raise SkyscannerSourceError(message or "Skyscanner fallback failed.") from error
            raise SkyscannerSourceError(
                f"Skyscanner 瀏覽器 fallback 失敗（{type(error).__name__}）。"
            ) from error
        if not isinstance(page, SkyscannerPage):
            logger.warning(
                "Skyscanner transport=playwright_fallback status=error reason=invalid_response"
            )
            raise SkyscannerSourceError(
                "Skyscanner 瀏覽器 fallback 回傳格式無效。"
            )
        if page.payload is None or not _is_complete_payload(page.payload):
            logger.warning(
                "Skyscanner transport=playwright_fallback status=error reason=incomplete"
            )
            raise SkyscannerSourceError(
                "Skyscanner 瀏覽器 fallback 未取得完整結果。"
            )
        logger.info("Skyscanner transport=playwright_fallback status=ok")
        return page

    def _fetch_via_http(
        self, query: SkyscannerQuery, deadline: float
    ) -> dict[str, Any]:
        with self._lock:
            client = self._client()
            session = self._ensure_session(client, query, deadline)
            headers = self._api_headers(session, query)
            origin_id = session.entities[query.origin]
            destination_id = session.entities[query.destination]
            body = query.create_body(origin_id, destination_id)
            payload = self._post_radar(
                client, query, headers, body, deadline
            )
            return self._poll_until_complete(
                client, query, session, headers, payload, deadline
            )

    def _ensure_session(
        self,
        client: Any,
        query: SkyscannerQuery,
        deadline: float,
    ) -> SkyscannerSession:
        session = self._session
        now = self._clock()
        if (
            session is not None
            and now - session.fetched_at < self._session_ttl
            and query.origin in session.entities
            and query.destination in session.entities
        ):
            return session
        html = self._get_search_html(client, query, deadline)
        if _is_challenge_html(html):
            raise SkyscannerBlocked(
                "Skyscanner 搜尋頁被反爬驗證擋下。"
            )
        config = extract_flight_search_config(html)
        origin_node = config.get("origin")
        destination_node = config.get("destination")
        origin_iata = origin_node.get("id") if isinstance(origin_node, dict) else None
        dest_iata = destination_node.get("id") if isinstance(destination_node, dict) else None
        origin_entity = _entity_id(origin_node)
        dest_entity = _entity_id(destination_node)
        if (
            not isinstance(origin_iata, str)
            or not isinstance(dest_iata, str)
            or origin_entity is None
            or dest_entity is None
            or origin_iata.strip().upper() != query.origin
            or dest_iata.strip().upper() != query.destination
        ):
            raise SkyscannerSourceError(
                "Skyscanner search page did not match the requested route."
            )
        entities = dict(session.entities) if session is not None else {}
        entities[query.origin] = origin_entity
        entities[query.destination] = dest_entity
        new_session = SkyscannerSession(
            fetched_at=self._clock(),
            view_id=_extract_view_id(html),
            entities=entities,
        )
        self._session = new_session
        return new_session

    def _get_search_html(
        self,
        client: Any,
        query: SkyscannerQuery,
        deadline: float,
    ) -> str:
        headers = {
            "accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "*/*;q=0.8"
            ),
            "accept-language": "zh-TW,zh;q=0.9,en;q=0.8",
        }
        try:
            response = client.get(
                query.url(),
                headers=headers,
                timeout=self._remaining(deadline),
            )
        except httpx.TimeoutException as error:
            raise TimeoutError("Skyscanner 查詢逾時。") from error
        except Exception as error:
            if isinstance(error, (SkyscannerSourceError, TimeoutError)):
                raise
            raise SkyscannerSourceError("Skyscanner request failed.") from error
        status = getattr(response, "status_code", None)
        final_url = str(getattr(response, "url", "") or "")
        text = _response_text(response)
        if _CHALLENGE_URL_MARKER in final_url:
            raise SkyscannerBlocked("Skyscanner 被反爬驗證擋下。")
        if _is_challenge_html(text) or (
            status == 403
            and (
                _is_blocked_payload(_response_json(response))
                or '"blocked"' in text
                or "captcha" in text.lower()
            )
        ):
            raise SkyscannerBlocked("Skyscanner 被反爬驗證擋下。")
        if status != 200:
            raise SkyscannerSourceError(
                f"Skyscanner search page returned HTTP {status}."
            )
        if not text:
            raise SkyscannerSourceError(
                "Skyscanner search page returned an empty response."
            )
        return text

    @staticmethod
    def _api_headers(
        session: SkyscannerSession, query: SkyscannerQuery
    ) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": SKYSCANNER_BASE_URL,
            "Referer": query.url(),
            "X-Skyscanner-ChannelId": "website",
            "X-Skyscanner-Market": query.market,
            "X-Skyscanner-Locale": query.locale,
            "X-Skyscanner-Currency": query.currency,
            "X-Skyscanner-ViewId": session.view_id,
            "X-Skyscanner-TrustedFunnelId": session.view_id,
            "X-Skyscanner-Ads-Sponsored-View-Type": "ADS_SPONSORED_VIEW_DAY_VIEW",
            "X-Skyscanner-Combined-Results-Rail": "true",
            "X-Skyscanner-Consent-Adverts": "false",
            "X-Skyscanner-Skip-Accommodation-Carhire": "true",
        }

    def _check_response(
        self, response: Any, *, context: str
    ) -> dict[str, Any]:
        status = getattr(response, "status_code", None)
        payload = _response_json(response)
        if _is_blocked_payload(payload):
            raise SkyscannerBlocked("Skyscanner 被反爬驗證擋下。")
        if status == 403:
            text = _response_text(response)
            if _CHALLENGE_URL_MARKER in text or '"blocked"' in text or "captcha" in text.lower():
                raise SkyscannerBlocked("Skyscanner 被反爬驗證擋下。")
            raise SkyscannerSourceError(
                f"Skyscanner {context} returned HTTP 403."
            )
        if status != 200:
            raise SkyscannerSourceError(
                f"Skyscanner {context} returned HTTP {status}."
            )
        if not isinstance(payload, dict):
            raise SkyscannerSourceError(
                f"Skyscanner {context} returned malformed JSON."
            )
        return payload

    def _post_json(
        self,
        client: Any,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any],
        deadline: float,
        context: str,
    ) -> dict[str, Any]:
        try:
            response = client.post(
                url,
                headers=headers,
                json=body,
                timeout=self._remaining(deadline),
            )
        except httpx.TimeoutException as error:
            raise TimeoutError("Skyscanner 查詢逾時。") from error
        except Exception as error:
            if isinstance(error, (SkyscannerSourceError, TimeoutError)):
                raise
            raise SkyscannerSourceError("Skyscanner request failed.") from error
        return self._check_response(response, context=context)

    def _get_json(
        self,
        client: Any,
        url: str,
        *,
        headers: dict[str, str],
        deadline: float,
        context: str,
    ) -> dict[str, Any]:
        try:
            response = client.get(
                url,
                headers=headers,
                timeout=self._remaining(deadline),
            )
        except httpx.TimeoutException as error:
            raise TimeoutError("Skyscanner 查詢逾時。") from error
        except Exception as error:
            if isinstance(error, (SkyscannerSourceError, TimeoutError)):
                raise
            raise SkyscannerSourceError("Skyscanner request failed.") from error
        return self._check_response(response, context=context)

    def _post_radar(
        self,
        client: Any,
        query: SkyscannerQuery,
        headers: dict[str, str],
        body: dict[str, Any],
        deadline: float,
    ) -> dict[str, Any]:
        url = f"{SKYSCANNER_BASE_URL}{RADAR_SEARCH_PATH}/"
        return self._post_json(
            client,
            url,
            headers=headers,
            body=body,
            deadline=deadline,
            context="radar API",
        )

    def _poll_until_complete(
        self,
        client: Any,
        query: SkyscannerQuery,
        session: SkyscannerSession,
        headers: dict[str, str],
        initial: dict[str, Any],
        deadline: float,
    ) -> dict[str, Any]:
        payload = initial
        session_id = self._session_id(payload)
        while True:
            status = _context_status(payload)
            if status == "complete":
                if not _has_results_list(payload):
                    raise SkyscannerSourceError(
                        "Skyscanner response is missing itinerary results."
                    )
                return payload
            if status not in ("incomplete", "incomplete_not_modified"):
                raise SkyscannerSourceError(
                    "Skyscanner returned an unknown search status."
                )
            new_session_id = self._session_id(payload)
            if new_session_id is not None:
                session_id = new_session_id
            if session_id is None:
                raise SkyscannerSourceError(
                    "Skyscanner response is missing its search session."
                )
            remaining = self._remaining(deadline)
            sleep_seconds = min(self._poll_interval, remaining)
            if sleep_seconds > 0:
                time.sleep(sleep_seconds)
            remaining = self._remaining(deadline)
            url = (
                f"{SKYSCANNER_BASE_URL}{RADAR_SEARCH_PATH}/{session_id}"
            )
            payload = self._get_json(
                client,
                url,
                headers=headers,
                deadline=deadline,
                context="radar poll",
            )

    @staticmethod
    def _session_id(payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        context = payload.get("context")
        if not isinstance(context, dict):
            return None
        raw = context.get("sessionId")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None


__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SESSION_TTL_SECONDS",
    "SkyscannerHttpTransport",
    "SkyscannerSession",
    "extract_flight_search_config",
]
