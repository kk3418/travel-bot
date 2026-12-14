from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import Settings
from .fast_flights_provider import FastFlightsProvider
from .line import HttpLineClient, LineApiError, LineClient, verify_signature
from .provider import FlightProvider
from .scheduler import DailyScheduler
from .service import TravelBotService
from .store import NotificationStore

logger = logging.getLogger(__name__)
MAX_WEBHOOK_BODY_BYTES = 1_000_000


def create_app(
    settings: Settings,
    provider: FlightProvider | None = None,
    line_client: LineClient | None = None,
    store: NotificationStore | None = None,
    start_scheduler: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    notification_store = store or NotificationStore(settings.state_path)
    if provider is None:
        flight_provider: FlightProvider = FastFlightsProvider()
    else:
        flight_provider = provider
    line = line_client or HttpLineClient(settings.line_channel_access_token)
    service = TravelBotService(
        settings, flight_provider, line, notification_store, clock=clock
    )
    scheduler = DailyScheduler(settings, service)
    background_tasks: set[asyncio.Task[Any]] = set()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            await scheduler.start()
        yield
        await scheduler.stop()
        for task in tuple(background_tasks):
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        close_provider = getattr(flight_provider, "close", None)
        if close_provider is not None:
            await close_provider()
        close_line = getattr(line, "close", None)
        if close_line is not None:
            await close_line()
        notification_store.close()

    app = FastAPI(title="Travel Bot", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.service = service
    app.state.store = notification_store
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
            task = asyncio.create_task(_handle_event(event, settings, service, line, notification_store))
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)
        return JSONResponse({"status": "ok"})

    return app


async def _handle_event(
    event: dict[str, Any],
    settings: Settings,
    service: TravelBotService,
    line: LineClient,
    store: NotificationStore,
) -> None:
    event_type = event.get("type")
    if not isinstance(event_type, str) or event_type not in {"message", "follow"}:
        return
    source = event.get("source")
    if not isinstance(source, dict) or source.get("type") != "user":
        return
    sender_id = source.get("userId", "")
    if not isinstance(sender_id, str) or sender_id not in settings.line_allowed_user_ids:
        return

    event_id = event.get("webhookEventId")
    if event_type == "message":
        message = event.get("message")
        if not isinstance(message, dict) or message.get("type") != "text":
            return
        event_id = event_id or message.get("id")
    if isinstance(event_id, str) and event_id:
        if not store.claim_webhook_event(event_id, datetime.now(settings.timezone)):
            return

    reply_token = event.get("replyToken")
    if not isinstance(reply_token, str) or not reply_token:
        if event_type == "follow":
            logger.warning("Follow event has no reply token; skipping welcome.")
        return

    if event_type == "follow":
        try:
            await service.handle_follow(reply_token)
        except Exception:
            logger.exception("Could not process LINE follow event.")
        return

    from .commands import (
        CommandError,
        parse_immediate_command,
        parse_trip_days_command,
    )

    text = str(message.get("text", ""))
    try:
        if parse_immediate_command(text):
            await service.handle_immediate_query(reply_token, sender_id)
            return
        trip_days_command = parse_trip_days_command(text)
        if trip_days_command is None:
            return
        action, value = trip_days_command
        await service.handle_trip_days_command(
            reply_token, sender_id, action, value
        )
    except CommandError as error:
        try:
            await line.reply(reply_token, str(error))
        except LineApiError:
            logger.exception("Could not send LINE command error.")
    except Exception:
        logger.exception("Could not process LINE webhook event.")
