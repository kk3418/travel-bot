from __future__ import annotations

import asyncio
import html
import logging
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import httpx

from ..models import FlightOffer, SearchOutcome
from .base import (
    InboundEvent,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportError,
)
from .commands import TELEGRAM_COMMAND_MENU
from .message import CarouselMessage, Message, StatusMessage

if TYPE_CHECKING:
    from ..config import Settings
    from ..service import TravelBotService
    from ..store import NotificationStore

logger = logging.getLogger(__name__)

# Telegram Bot API limits.
TELEGRAM_MAX_TEXT_CHARS = 4096
# Mirror LINE's carousel page cap so both channels show the same top offers.
TELEGRAM_MAX_OFFERS = 8
TELEGRAM_OVERSIZED_WARNING = (
    "{count} 筆機票因訊息超過 Telegram 字數限制，已略過。"
)

POLL_TIMEOUT = 50  # long-polling seconds
POLL_RETRY_DELAY = 5.0  # seconds between failed getUpdates calls


class TelegramApiError(TransportError):
    pass


# --- Rendering neutral messages to Telegram payloads ---


def _format_time(value: object) -> str:
    return value.strftime("%H:%M")  # type: ignore[union-attr]


def _format_duration(minutes: int) -> str:
    hours, remainder = divmod(minutes, 60)
    if hours and remainder:
        return f"{hours} 小時 {remainder} 分"
    if hours:
        return f"{hours} 小時"
    return f"{remainder} 分"


def _escape(value: object) -> str:
    """Escape dynamic text for Telegram's HTML parse mode."""
    return html.escape(str(value), quote=True)


def offer_text(offer: FlightOffer) -> str:
    """One offer rendered as compact summary plus a collapsed HTML detail block."""
    summary = (
        f"{_escape(offer.departure_date.isoformat())}｜"
        f"{_escape(offer.airline)}｜來回總價 NT${offer.total_price_twd:,}"
    )
    details = "\n".join(
        (
            f"{_escape(offer.origin)} ⇄ {_escape(offer.destination)}",
            (
                f"去程 {_escape(_format_time(offer.departure_time))}–"
                f"{_escape(_format_time(offer.arrival_time))}"
                f"（{_escape(_format_duration(offer.duration_minutes))}）"
            ),
            f"回程 {_escape(offer.return_date.isoformat())}",
        )
    )
    return (
        "✈️ 低價機票提醒\n"
        f"{summary}\n"
        f"<blockquote expandable>{details}</blockquote>"
    )


def carousel_text(message: CarouselMessage) -> str:
    """All offer blocks plus an optional failure annotation as one HTML body."""
    blocks = [offer_text(offer) for offer in message.offers]
    if message.failed_dates:
        blocks.append(f"⚠️ 部分日期查價失敗（{len(message.failed_dates)} 天）")
    return "\n\n".join(blocks)


def _inline_keyboard(message: CarouselMessage) -> dict[str, object]:
    """Booking-URL buttons, two per row, in offer order."""
    buttons = [
        {
            "text": f"查看 {offer.departure_date.isoformat()} 航班",
            "url": offer.booking_url,
        }
        for offer in message.offers
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    return {"inline_keyboard": rows}


def _message_payload(message: Message) -> dict[str, object]:
    if isinstance(message, StatusMessage):
        payload: dict[str, object] = {"text": _fit_text(message.text)}
        if message.reply_markup is not None:
            payload["reply_markup"] = message.reply_markup
        return payload
    if isinstance(message, CarouselMessage):
        text = carousel_text(message)
        if len(text) > TELEGRAM_MAX_TEXT_CHARS:
            raise TelegramApiError(
                "Telegram HTML message exceeds the 4096-character limit."
            )
        return {
            "parse_mode": "HTML",
            "text": text,
            "reply_markup": _inline_keyboard(message),
        }
    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def _fit_text(text: str) -> str:
    """Telegram counts characters (not UTF-16 code units); truncate if needed."""
    if len(text) <= TELEGRAM_MAX_TEXT_CHARS:
        return text
    return text[: TELEGRAM_MAX_TEXT_CHARS]


def message_payloads(messages: tuple[Message, ...]) -> list[dict[str, object]]:
    """Render neutral messages to Telegram sendMessage payloads.

    Telegram sends one message per call, so each neutral message maps to its
    own payload (no 5-message batch like LINE). Carousel HTML is composed to
    fit and is never truncated mid-markup.
    """
    if not messages:
        raise TelegramApiError("At least one Telegram message is required.")
    return [_message_payload(message) for message in messages]


# --- Composition (applying Telegram limits to a search outcome) ---


def _carousel_fit_length(
    offers: tuple[FlightOffer, ...],
    failed_dates: tuple[date, ...],
) -> int:
    """Equivalent Telegram budget: rendered HTML plus booking URLs.

    URLs live in inline buttons rather than in the message body, but the
    existing limit semantics still budget them so oversized URLs keep dropping
    offers instead of being sent to Telegram unchecked.
    """
    message = CarouselMessage(offers=offers, failed_dates=failed_dates)
    return len(carousel_text(message)) + sum(
        len(offer.booking_url) for offer in offers
    )


def compose_telegram(outcome: SearchOutcome) -> tuple[Message, ...]:
    """Compose neutral messages from a results outcome for Telegram.

    Caps offers at ``TELEGRAM_MAX_OFFERS`` and drops offers that would exceed
    Telegram's 4096-character budget (rendered HTML plus booking URL, either
    individually or in aggregate), so the pipeline never produces content
    Telegram would reject. When every offer is dropped, returns a warning
    ``StatusMessage`` (mirroring LINE's oversized-offer warning) so the user
    is not left with silence.
    """
    if outcome.status != "results":
        return ()
    top = tuple(outcome.offers[:TELEGRAM_MAX_OFFERS])
    if not top:
        return ()
    deliverable = tuple(
        offer
        for offer in top
        if len(offer_text(offer)) + len(offer.booking_url)
        <= TELEGRAM_MAX_TEXT_CHARS
    )
    dropped = len(top) - len(deliverable)
    fitted = deliverable
    while fitted and (
        _carousel_fit_length(fitted, outcome.failed_dates)
        > TELEGRAM_MAX_TEXT_CHARS
    ):
        fitted = fitted[:-1]
        dropped += 1
    if not fitted:
        return (
            StatusMessage(
                TELEGRAM_OVERSIZED_WARNING.format(
                    count=dropped or len(outcome.offers)
                )
            ),
        )
    if dropped:
        logger.warning(
            "Skipped %s offers that did not fit the Telegram text limit.",
            dropped,
        )
    return (CarouselMessage(offers=fitted, failed_dates=outcome.failed_dates),)


class HttpTelegramClient:
    def __init__(
        self,
        bot_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.bot_token = bot_token.strip()
        self._client = httpx.AsyncClient(
            base_url=f"https://api.telegram.org/bot{self.bot_token}/",
            timeout=httpx.Timeout(10.0),
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.bot_token)

    def compose(self, outcome: SearchOutcome) -> tuple[Message, ...]:
        return compose_telegram(outcome)

    async def reply(
        self, target: ReplyTarget, messages: tuple[Message, ...]
    ) -> None:
        await self._send(target.key, messages)

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        await self._send(user, messages)

    async def set_my_commands(self) -> None:
        payload = {
            "commands": [
                {"command": name, "description": description}
                for name, description in TELEGRAM_COMMAND_MENU
            ]
        }
        await self._post("setMyCommands", payload)

    async def get_updates(self, offset: int, timeout: int = POLL_TIMEOUT) -> list[dict[str, Any]]:
        params: dict[str, object] = {
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        if offset:
            params["offset"] = offset
        try:
            response = await self._client.post("getUpdates", json=params)
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise TelegramApiError(
                f"Telegram getUpdates failed: {self._safe_error(error)}"
            ) from None
        data = response.json()
        result = data.get("result")
        return result if isinstance(result, list) else []

    async def _send(self, chat_id: str, messages: tuple[Message, ...]) -> None:
        for payload in message_payloads(messages):
            await self._post("sendMessage", {"chat_id": chat_id, **payload})

    def _safe_error(self, error: httpx.HTTPError) -> str:
        detail = str(error)
        if self.bot_token:
            detail = detail.replace(self.bot_token, "***")
        return detail

    async def _post(self, method: str, payload: dict[str, object]) -> None:
        if not self.bot_token:
            raise TelegramApiError("TELEGRAM_BOT_TOKEN is not configured.")
        try:
            response = await self._client.post(method, json=payload)
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise TelegramApiError(
                f"Telegram API request failed: {self._safe_error(error)}"
            ) from None

    async def close(self) -> None:
        await self._client.aclose()


# --- Inbound normalization ---


def normalize_update(
    update: dict[str, Any], settings: Settings
) -> InboundEvent | None:
    """Normalize a Telegram update into an ``InboundEvent``, or None to ignore.

    Only private one-to-one chats are accepted; group/channel updates,
    non-text updates, and messages without a usable chat id are silently
    ignored (matching LINE's silent behaviour). ``settings`` is retained for
    call-site compatibility and future per-channel parsing options.
    """
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    chat_id = chat.get("id")
    if chat_id is None:
        return None
    user_id = str(chat_id)
    if not user_id.strip():
        return None
    text = message.get("text")
    if not isinstance(text, str):
        return None
    recipient = Recipient(TELEGRAM_CHANNEL, user_id)
    target = ReplyTarget(user_id, channel=TELEGRAM_CHANNEL)
    stripped = text.strip()
    parts = stripped.split()
    if not parts:
        # Empty / whitespace-only message: silently ignore.
        return None
    head = parts[0]
    if head.startswith("/") and "@" in head:
        head = head.split("@", 1)[0]
    if head == "/start":
        return InboundEvent(recipient=recipient, target=target, kind="welcome")
    return InboundEvent(recipient=recipient, target=target, kind="message", text=stripped)


# --- Long-polling loop ---


class TelegramPoller:
    """Long-poll Telegram getUpdates and dispatch updates to the service.

    The offset is persisted before updates are processed (at-most-once), so a
    restart does not re-run an already-acknowledged command.
    """

    def __init__(
        self,
        settings: Settings,
        client: HttpTelegramClient,
        service: TravelBotService,
        store: NotificationStore,
    ) -> None:
        self.settings = settings
        self.client = client
        self.service = service
        self.store = store
        self._task: asyncio.Task[object] | None = None
        self._background_tasks: set[asyncio.Task[object]] = set()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())
        registration = asyncio.create_task(self._register_commands())
        self._background_tasks.add(registration)
        registration.add_done_callback(self._background_tasks.discard)

    async def _register_commands(self) -> None:
        try:
            await self.client.set_my_commands()
        except Exception:
            logger.warning("Could not register Telegram commands.", exc_info=True)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        for task in tuple(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)

    async def _run(self) -> None:
        offset = self.store.get_telegram_offset()
        while True:
            try:
                updates = await self.client.get_updates(offset=offset)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Telegram getUpdates failed.")
                await asyncio.sleep(POLL_RETRY_DELAY)
                continue
            if not updates:
                continue
            offset = max(int(update["update_id"]) for update in updates) + 1
            # Persist before processing so a crash never replays an already
            # acknowledged command.
            self.store.save_telegram_offset(offset, datetime.now(self.settings.timezone))
            for update in updates:
                try:
                    event = normalize_update(update, self.settings)
                except Exception:
                    # A malformed update must not kill the poll loop.
                    logger.exception("Could not normalize a Telegram update.")
                    continue
                if event is None:
                    continue
                task = asyncio.create_task(self._dispatch(event))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

    async def _dispatch(self, event: InboundEvent) -> None:
        try:
            await self.service.handle_inbound(event)
        except Exception:
            logger.exception("Could not process Telegram update.")
