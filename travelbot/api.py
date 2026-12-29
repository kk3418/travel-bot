from __future__ import annotations

import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any, Callable

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .config import Settings
from .criteria import (
    SearchValidationError,
    default_date_range,
    normalize_destination,
    parse_airlines_value,
    parse_date_value,
    parse_max_stops_value,
    validate_criteria,
)
from .google_flights_provider import GoogleFlightsProvider
from .skyscanner_provider import SkyscannerProvider
from .sources import SOURCE_GOOGLE, SOURCE_SKYSCANNER
from .bot.base import (
    ChatTransport,
    InboundEvent,
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportRouter,
)
from .bot.line import HttpLineClient, verify_signature
from .bot.telegram import HttpTelegramClient, TelegramPoller
from .models import SearchCriteria
from .provider import FlightProvider, RoutingFlightProvider
from .scheduler import DailyScheduler
from .serialization import serialize_outcome as _serialize_outcome
from .service import RATE_LIMITED_MESSAGE, TravelBotService
from .store import NotificationStore
from .web_api import register_line_web_routes
from .web_auth import LineWebAuth, parse_bearer_token

logger = logging.getLogger(__name__)

# The /explore-flights-price endpoint authenticates with one static token and
# has no per-caller identity; all its searches share this rate-limit key.
HTTP_API_RATE_LIMIT_KEY = "http:query-token"
MAX_WEBHOOK_BODY_BYTES = 1_000_000

QUERY_TOKEN_UNCONFIGURED_MESSAGE = (
    "HTTP 查詢未設定 token；請在 .env 設定 HTTP_QUERY_TOKEN 後重啟服務。"
)


def create_app(
    settings: Settings,
    provider: FlightProvider | None = None,
    transport: TransportRouter | ChatTransport | None = None,
    store: NotificationStore | None = None,
    start_scheduler: bool = True,
    clock: Callable[[], datetime] | None = None,
    *,
    provision_line_menu: bool = True,
) -> FastAPI:
    notification_store = store or NotificationStore(settings.state_path)
    web_auth = LineWebAuth(notification_store)
    if provider is None:
        flight_provider: FlightProvider = RoutingFlightProvider(
            {
                SOURCE_GOOGLE: GoogleFlightsProvider(),
                SOURCE_SKYSCANNER: SkyscannerProvider(),
            }
        )
    else:
        flight_provider = provider

    line_client: HttpLineClient | None = None
    telegram_client: HttpTelegramClient | None = None
    service_holder: dict[str, TravelBotService] = {}

    def line_settings_url(user_id: str) -> str:
        return service_holder["service"].line_settings_url(user_id)

    def telegram_settings_url(chat_id: str) -> str:
        return service_holder["service"].telegram_settings_url(chat_id)

    if transport is None:
        line_client = HttpLineClient(
            settings.line_channel_access_token,
            settings_url_factory=line_settings_url,
        )
        telegram_client = HttpTelegramClient(
            settings.telegram_bot_token,
            settings_url_factory=telegram_settings_url,
        )
        router = TransportRouter(
            {LINE_CHANNEL: line_client, TELEGRAM_CHANNEL: telegram_client}
        )
    elif isinstance(transport, TransportRouter):
        router = transport
    else:
        # A single channel transport (tests): treat it as LINE-only.
        router = TransportRouter({LINE_CHANNEL: transport})

    service = TravelBotService(
        settings,
        flight_provider,
        router,
        notification_store,
        clock=clock,
        web_auth=web_auth,
    )
    service_holder["service"] = service
    scheduler = DailyScheduler(settings, service)

    telegram_poller: TelegramPoller | None = None
    if telegram_client is not None and telegram_client.configured:
        telegram_poller = TelegramPoller(
            settings, telegram_client, service, notification_store
        )
    background_tasks: set[asyncio.Task[Any]] = set()

    async def _provision_line_rich_menu() -> None:
        assert line_client is not None
        try:
            rich_menu_id = await line_client.ensure_default_rich_menu()
            logger.info("LINE rich menu ready: %s", rich_menu_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Could not provision LINE rich menu.", exc_info=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            await scheduler.start()
        if telegram_poller is not None:
            await telegram_poller.start()
        provision_task: asyncio.Task[None] | None = None
        if (
            provision_line_menu
            and line_client is not None
            and line_client.configured
        ):
            provision_task = asyncio.create_task(_provision_line_rich_menu())
        yield
        if provision_task is not None:
            if not provision_task.done():
                provision_task.cancel()
            await asyncio.gather(provision_task, return_exceptions=True)
        if telegram_poller is not None:
            await telegram_poller.stop()
        await scheduler.stop()
        await service.close()
        for task in tuple(background_tasks):
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        close_provider = getattr(flight_provider, "close", None)
        if close_provider is not None:
            await close_provider()
        await router.close()
        notification_store.close()

    app = FastAPI(
        title="Travel Bot",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.service = service
    app.state.store = notification_store
    app.state.web_auth = web_auth
    app.state.provider = flight_provider

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "flight_source": "configured" if flight_provider.configured else "unconfigured",
            "line_webhook": (
                "configured"
                if settings.line_channel_secret and settings.line_channel_access_token
                else "unconfigured"
            ),
            "telegram_bot": (
                "configured" if settings.telegram_bot_token else "unconfigured"
            ),
        }

    @app.post("/webhook")
    async def webhook(request: Request) -> JSONResponse:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_WEBHOOK_BODY_BYTES:
                    return JSONResponse({"error": "payload too large"}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "invalid content length"}, status_code=400)
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        if not settings.line_channel_secret:
            return JSONResponse({"error": "LINE webhook is not configured"}, status_code=503)
        signature = request.headers.get("x-line-signature", "")
        if not verify_signature(body, signature, settings.line_channel_secret):
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            return JSONResponse({"error": "invalid webhook payload"}, status_code=400)

        # Ack LINE immediately; event work and searches happen asynchronously.
        for event in payload["events"]:
            if not isinstance(event, dict):
                continue
            task = asyncio.create_task(_handle_event(event, settings, service, notification_store))
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)
        return JSONResponse({"status": "ok"})

    @app.get("/explore-flights-price")
    async def explore_flights_price(
        authorization: str | None = Header(default=None),
        destination: str | None = None,
        date_start: str | None = None,
        date_end: str | None = None,
        airlines: str | None = None,
        max_stops: str | None = None,
    ) -> JSONResponse:
        """JSON query endpoint for non-LINE clients (Apple Shortcuts et al.).

        The token is always required, even for loopback callers, because the
        public ngrok tunnel forwards remote traffic that this process cannot
        distinguish from local traffic. Empty HTTP_QUERY_TOKEN fails closed.
        Query parameters are accepted as raw strings so invalid values return
        the documented HTTP 400 JSON error instead of FastAPI's 422. The
        endpoint has no per-caller identity (one static token), so its
        searches share one fixed pseudo-user rate-limit key.
        """
        if not settings.query_token:
            return JSONResponse(
                {"error": QUERY_TOKEN_UNCONFIGURED_MESSAGE}, status_code=503
            )
        if not _authorized(authorization, settings.query_token):
            # The endpoint is reachable from the public ngrok domain, so
            # rejected attempts are worth a log line for operational
            # visibility. The attacker-supplied value is never logged.
            logger.warning(
                "Rejected an unauthorized /explore-flights-price request."
            )
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            _parse_api_criteria(
                settings,
                today=service.now().date(),
                destination=destination,
                date_start=date_start,
                date_end=date_end,
                airlines=airlines,
                max_stops=max_stops,
            )
        except SearchValidationError as error:
            return _invalid_query_parameters_response(error)

        def criteria_factory(day: date) -> SearchCriteria:
            return _parse_api_criteria(
                settings,
                today=day,
                destination=destination,
                date_start=date_start,
                date_end=date_end,
                airlines=airlines,
                max_stops=max_stops,
            )

        try:
            outcome = await service.search(
                manual=True,
                criteria_factory=criteria_factory,
                rate_limit_user_key=HTTP_API_RATE_LIMIT_KEY,
            )
        except SearchValidationError as error:
            return _invalid_query_parameters_response(error)
        if outcome.status == "rate_limited":
            return JSONResponse(
                {
                    "error": "rate_limited",
                    "message": RATE_LIMITED_MESSAGE,
                },
                status_code=429,
            )
        return JSONResponse(_serialize_outcome(outcome))

    register_line_web_routes(
        app, settings, service, notification_store, web_auth
    )
    return app


def _invalid_query_parameters_response(
    error: SearchValidationError,
) -> JSONResponse:
    payload: dict[str, object] = {
        "error": "invalid_query_parameters",
        "message": str(error),
    }
    if error.field:
        payload["field"] = error.field
    return JSONResponse(payload, status_code=400)


def _parse_api_criteria(
    settings: Settings,
    *,
    today: date,
    destination: str | None,
    date_start: str | None,
    date_end: str | None,
    airlines: str | None,
    max_stops: str | None = None,
) -> SearchCriteria:
    merged_destination = (
        settings.destination
        if destination is None
        else normalize_destination(destination, origin=settings.origin)
    )
    merged_airlines = (
        ()
        if airlines is None
        else parse_airlines_value(airlines)
    )
    default_start, default_end = default_date_range(today)
    merged_start = (
        default_start
        if date_start is None
        else parse_date_value(date_start, field="date_start")
    )
    merged_end = (
        default_end
        if date_end is None
        else parse_date_value(date_end, field="date_end")
    )
    criteria = SearchCriteria(
        origin=settings.origin,
        destination=merged_destination,
        date_start=merged_start,
        date_end=merged_end,
        airlines=merged_airlines,
        max_stops=parse_max_stops_value(max_stops),
    )
    validate_criteria(criteria, today=today)
    return criteria


def _authorized(authorization: str | None, token: str) -> bool:
    """Constant-time check of an ``Authorization: Bearer <token>`` header."""
    parsed = parse_bearer_token(authorization)
    if parsed is None:
        return False
    return hmac.compare_digest(
        parsed.encode("utf-8"), token.encode("utf-8")
    )


def _line_event_to_inbound(
    event: dict[str, Any],
    settings: Settings,
    store: NotificationStore,
) -> InboundEvent | None:
    """Normalize a LINE webhook event into an ``InboundEvent``, or None to ignore.

    Accepts any one-to-one user event (message, follow, unfollow, postback).
    Silently ignores non-user events, empty user ids, non-text messages,
    malformed postbacks, and duplicate webhook deliveries.
    """
    event_type = event.get("type")
    if not isinstance(event_type, str) or event_type not in {
        "message",
        "follow",
        "unfollow",
        "postback",
    }:
        return None
    source = event.get("source")
    if not isinstance(source, dict) or source.get("type") != "user":
        return None
    sender_id = source.get("userId", "")
    if not isinstance(sender_id, str) or not sender_id.strip():
        return None

    event_id = event.get("webhookEventId")
    message_text = ""
    if event_type == "message":
        message = event.get("message")
        if not isinstance(message, dict) or message.get("type") != "text":
            return None
        message_text = str(message.get("text", ""))
        if not message_text.strip():
            return None
        event_id = event_id or message.get("id")
    elif event_type == "postback":
        postback = event.get("postback")
        if not isinstance(postback, dict):
            return None
        data = postback.get("data")
        if not isinstance(data, str) or not data:
            return None
        params = postback.get("params")
        if not isinstance(params, dict):
            return None
        raw_date = params.get("date")
        if not isinstance(raw_date, str):
            return None
        try:
            parse_date_value(raw_date, field="date")
        except SearchValidationError:
            return None
        if not isinstance(event_id, str) or not event_id:
            return None

    reply_token = event.get("replyToken")
    has_reply_token = isinstance(reply_token, str) and bool(reply_token)
    target: ReplyTarget | None = None
    if event_type in {"follow", "unfollow"}:
        if has_reply_token:
            target = ReplyTarget(
                reply_token, channel=LINE_CHANNEL, user_id=sender_id
            )
    else:
        # Message and postback events are only usable with a reply token;
        # reject them before consuming their webhookEventId.
        if not has_reply_token:
            return None
        target = ReplyTarget(
            reply_token, channel=LINE_CHANNEL, user_id=sender_id
        )

    if isinstance(event_id, str) and event_id:
        if not store.claim_webhook_event(event_id, datetime.now(settings.timezone)):
            return None
    if event_type == "follow" and not has_reply_token:
        logger.warning("Follow event has no reply token; skipping welcome.")

    recipient = Recipient(LINE_CHANNEL, sender_id)
    if event_type == "follow":
        return InboundEvent(recipient=recipient, target=target, kind="welcome")
    if event_type == "unfollow":
        return InboundEvent(recipient=recipient, target=None, kind="unfollow")
    assert target is not None
    if event_type == "postback":
        return InboundEvent(recipient=recipient, target=target, kind="postback")
    return InboundEvent(
        recipient=recipient, target=target, kind="message", text=message_text
    )


async def _handle_event(
    event: dict[str, Any],
    settings: Settings,
    service: TravelBotService,
    store: NotificationStore,
) -> None:
    inbound = _line_event_to_inbound(event, settings, store)
    if inbound is None:
        return
    await service.handle_inbound(inbound)
