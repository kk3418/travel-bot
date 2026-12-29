from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .bot.base import LINE_CHANNEL, TELEGRAM_CHANNEL, Recipient
from .codes import NOTIFY_TIME_PATTERN
from .config import Settings
from .criteria import (
    DEFAULT_PUSH_RESULT_LIMIT,
    SearchValidationError,
    normalize_airlines,
    normalize_destination,
    normalize_max_stops,
    normalize_push_result_limit,
    normalize_source,
    parse_date_value,
    resolve_criteria,
)
from .models import UserSearchSettings
from .pricing import limit_outcome
from .serialization import serialize_outcome
from .service import TravelBotService, notify_start_date
from .store import NotificationStore
from .web_auth import LineWebAuth, parse_bearer_token
from .web_data import AIRLINE_CATALOG, AIRPORT_CATALOG

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
}
API_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_STATIC_ASSETS = {
    "settings.css": ("settings.css", "text/css; charset=utf-8"),
    "logic.js": ("logic.js", "text/javascript; charset=utf-8"),
    "settings.js": ("settings.js", "text/javascript; charset=utf-8"),
}
_MAX_JSON_BYTES = 65_536
_EXCHANGE_MAX_BYTES = 8_192


def register_line_web_routes(
    app: FastAPI,
    settings: Settings,
    service: TravelBotService,
    store: NotificationStore,
    web_auth: LineWebAuth,
) -> None:
    @app.get("/line/settings", response_class=HTMLResponse)
    async def line_settings_page() -> HTMLResponse:
        html, headers = _inline_settings_page()
        return HTMLResponse(html, headers=headers)

    @app.get("/line/settings/assets/{asset_name}")
    async def line_settings_asset(asset_name: str) -> Response:
        entry = _STATIC_ASSETS.get(asset_name)
        if entry is None:
            return Response(
                content='{"error":"not_found"}',
                status_code=404,
                media_type="application/json",
                headers=dict(API_HEADERS),
            )
        filename, media_type = entry
        content = (WEB_DIR / filename).read_bytes()
        return Response(
            content=content,
            media_type=media_type,
            headers=dict(STATIC_HEADERS),
        )

    @app.post("/api/line-web/token/exchange")
    async def exchange_token(request: Request) -> JSONResponse:
        try:
            data = await _read_json(request, max_bytes=_EXCHANGE_MAX_BYTES)
        except ValueError:
            return _json({"error": "invalid_request"}, 400)
        token = data.get("token")
        if not isinstance(token, str) or not token:
            return _json({"error": "invalid_request"}, 400)
        result = web_auth.exchange_short_token(token, now=service.now())
        if result is None:
            return _json({"error": "invalid_token"}, 401)
        long_token, expires_at = result
        return _json(
            {
                "token": long_token,
                "expires_at": expires_at.isoformat(),
                "token_type": "Bearer",
            }
        )

    @app.get("/api/line-web/settings")
    async def get_web_settings(request: Request) -> JSONResponse:
        recipient = _authenticated_recipient(request, service, web_auth)
        if recipient is None:
            return _unauthorized()
        try:
            return _json(_settings_payload(recipient, service, store))
        except Exception:
            logger.exception("Could not load LINE web settings.")
            return _internal_error()

    @app.put("/api/line-web/settings")
    async def update_web_settings(request: Request) -> JSONResponse:
        recipient = _authenticated_recipient(request, service, web_auth)
        if recipient is None:
            return _unauthorized()
        try:
            data = await _read_json(request)
            destination = normalize_destination(
                data.get("destination"), origin=settings.origin
            )
            start = parse_date_value(
                data.get("date_start"), field="date_start"
            )
            end = parse_date_value(data.get("date_end"), field="date_end")
            raw_airlines = data.get("airlines")
            if raw_airlines is None:
                airlines = None
            elif not isinstance(raw_airlines, list):
                return _invalid_field(
                    "airlines",
                    "航空公司清單需為至少 1 家的 2 碼英數代碼，或 null 表示不限。",
                )
            else:
                airlines = normalize_airlines(raw_airlines)
            try:
                max_stops = normalize_max_stops(data.get("max_stops"))
            except SearchValidationError as error:
                return _invalid_field("max_stops", str(error))
            if "source" in data:
                try:
                    source = normalize_source(data.get("source"))
                except SearchValidationError as error:
                    return _invalid_field("source", str(error))
            else:
                # Legacy settings pages omit source; preserve any saved
                # choice instead of resetting it to the default source.
                source = store.get_user_search_settings(
                    recipient.key
                ).source
            raw_notify = data.get("notify")
            if not isinstance(raw_notify, dict):
                return _invalid_field("notify", "推播設定格式錯誤。")
            enabled = raw_notify.get("enabled")
            if not isinstance(enabled, bool):
                return _invalid_field("enabled", "推播開關格式錯誤。")
            if "result_limit" in data:
                raw_result_limit = data["result_limit"]
            elif "result_limit" in raw_notify:
                # Legacy settings pages send notify.result_limit; accept it
                # only when the canonical top-level key is absent.
                raw_result_limit = raw_notify["result_limit"]
            else:
                raw_result_limit = DEFAULT_PUSH_RESULT_LIMIT
            try:
                result_limit = normalize_push_result_limit(raw_result_limit)
            except SearchValidationError as error:
                return _invalid_field("result_limit", str(error))
            current = service.now()
            today = current.date()
            time_value: str | None = None
            start_date = None
            if enabled:
                raw_time = raw_notify.get("time")
                if not isinstance(raw_time, str) or not NOTIFY_TIME_PATTERN.fullmatch(
                    raw_time
                ):
                    return _invalid_field(
                        "time",
                        "時間格式需為 HH:MM（24 小時制，00:00～23:59）。",
                    )
                time_value = raw_time
                start_date = notify_start_date(time_value, current)
            candidate = UserSearchSettings(
                destination=destination,
                date_start=start,
                date_end=end,
                airlines=airlines,
                max_stops=max_stops,
                source=source,
            )
            resolve_criteria(settings, candidate, today=today)
            store.save_web_settings_bundle(
                recipient.key,
                destination=destination,
                date_start=start,
                date_end=end,
                airlines=airlines,
                notify_enabled=enabled,
                notify_time=time_value,
                notify_start_date=start_date,
                now=current,
                max_stops=max_stops,
                result_limit=result_limit,
                source=source,
            )
            return _json(_settings_payload(recipient, service, store))
        except ValueError as error:
            if isinstance(error, SearchValidationError):
                return _validation_error(error, "destination")
            return _invalid_request()
        except Exception:
            logger.exception("Could not update LINE web settings.")
            return _internal_error()

    @app.post("/api/line-web/query")
    async def query_web(request: Request) -> JSONResponse:
        recipient = _authenticated_recipient(request, service, web_auth)
        if recipient is None:
            return _unauthorized()
        try:
            outcome = await service.search(
                manual=True,
                criteria_factory=lambda today: service.effective_criteria(
                    recipient, today=today
                ),
                rate_limit_user_key=recipient.key,
            )
            limited = limit_outcome(
                outcome,
                store.get_notify_setting(recipient.key).result_limit,
            )
            payload = serialize_outcome(limited)
            # Keep provider-internal error detail out of the public web API.
            payload.pop("error_message", None)
            return _json(payload)
        except SearchValidationError as error:
            return _validation_error(error, "query")
        except Exception:
            logger.exception("Could not run LINE web query.")
            return _internal_error()


def _inline_settings_page() -> tuple[str, dict[str, str]]:
    """Inline CSS/JS so ngrok's browser warning cannot intercept subresources."""
    html = (WEB_DIR / "settings.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "settings.css").read_text(encoding="utf-8")
    logic = (WEB_DIR / "logic.js").read_text(encoding="utf-8")
    settings_js = (WEB_DIR / "settings.js").read_text(encoding="utf-8")
    script = logic + "\n" + settings_js
    if "</script" in script.lower() or "</style" in css.lower():
        raise RuntimeError("Inline settings assets contain a closing tag.")
    html = html.replace(
        "<!-- INLINE_SETTINGS_STYLE -->", f"<style>{css}</style>"
    ).replace(
        "<!-- INLINE_SETTINGS_SCRIPT -->", f"<script>{script}</script>"
    )
    headers = dict(STATIC_HEADERS)
    headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src {_csp_hash(script)}; "
        f"style-src {_csp_hash(css)}; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    )
    return html, headers


def _csp_hash(content: str) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


def _authenticated_recipient(
    request: Request,
    service: TravelBotService,
    web_auth: LineWebAuth,
) -> Recipient | None:
    authorization = request.headers.get("authorization")
    token = parse_bearer_token(authorization)
    if token is None:
        return None
    user_key = web_auth.authenticate_long_token(token, now=service.now())
    if user_key is None:
        return None
    channel, separator, user_id = user_key.partition(":")
    if not separator or channel not in {LINE_CHANNEL, TELEGRAM_CHANNEL}:
        return None
    if not user_id:
        return None
    return Recipient(channel, user_id)


async def _read_json(
    request: Request, *, max_bytes: int = _MAX_JSON_BYTES
) -> dict[str, Any]:
    raw = await request.body()
    if not raw or len(raw) > max_bytes:
        raise ValueError("invalid JSON body")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
        raise ValueError("invalid JSON body") from error
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def _settings_payload(
    recipient: Recipient,
    service: TravelBotService,
    store: NotificationStore,
) -> dict[str, object]:
    today = service.now().date()
    # Settings reads (initial load and Revert) must stay side-effect free:
    # normalize expired ranges in memory without writing them back.
    criteria = service.effective_criteria(
        recipient, today=today, persist_normalized=False
    )
    notify_setting = store.get_notify_setting(recipient.key)
    return {
        "origin": criteria.origin,
        "destination": criteria.destination,
        "date_start": criteria.date_start.isoformat(),
        "date_end": criteria.date_end.isoformat(),
        "airlines": list(criteria.airlines) if criteria.airlines else None,
        "max_stops": criteria.max_stops,
        "source": criteria.source,
        "result_limit": notify_setting.result_limit,
        "notify": {
            "enabled": notify_setting.enabled,
            "time": notify_setting.daily_time
            if notify_setting.enabled
            else None,
        },
        "today": today.isoformat(),
        "date_bounds": {
            "start_min": today.isoformat(),
        },
        "airports": [dict(entry) for entry in AIRPORT_CATALOG],
        "airlines_catalog": [dict(entry) for entry in AIRLINE_CATALOG],
    }


def _json(payload: dict[str, object], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        payload,
        status_code=status_code,
        headers=dict(API_HEADERS),
    )


def _invalid_request() -> JSONResponse:
    return _json({"error": "invalid_request"}, 400)


def _invalid_field(field: str, message: str) -> JSONResponse:
    return _json(
        {"error": "invalid_request", "field": field, "message": message},
        400,
    )


def _validation_error(
    error: SearchValidationError, fallback_field: str
) -> JSONResponse:
    return _invalid_field(error.field or fallback_field, str(error))


def _unauthorized() -> JSONResponse:
    return _json({"error": "unauthorized"}, 401)


def _internal_error() -> JSONResponse:
    return _json({"error": "internal_error"}, 500)
