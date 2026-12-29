from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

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
from .compose import (
    MAX_COMPOSE_MESSAGES as TELEGRAM_MAX_MESSAGES,
    OFFERS_PER_MESSAGE as TELEGRAM_OFFERS_PER_MESSAGE,
    _format_duration,
    _format_time,
    compact_offer_airline_tag,
    format_return_line,
    paginate_with_tail_degradation,
)
from .message import CarouselMessage, Message, StatusMessage
from .texts import transfer_tag_text

if TYPE_CHECKING:
    from ..config import Settings
    from ..service import TravelBotService
    from ..store import NotificationStore

logger = logging.getLogger(__name__)

# Telegram Bot API limits.
TELEGRAM_MAX_TEXT_CHARS = 4096
TELEGRAM_SETTINGS_BUTTON_TEXT = "開啟設定"
# Derived from the shared composition cap (see bot.compose); Telegram
# renders at most 5 messages of at most 5 offers each (25 offers total).
TELEGRAM_MAX_OFFERS = TELEGRAM_OFFERS_PER_MESSAGE * TELEGRAM_MAX_MESSAGES
TELEGRAM_OVERSIZED_WARNING = (
    "{count} 筆機票因訊息超過 Telegram 字數限制，已略過。"
)

POLL_TIMEOUT = 50  # long-polling seconds
POLL_RETRY_DELAY = 5.0  # seconds between failed getUpdates calls
TELEGRAM_POLL_CONNECT_TIMEOUT = 10.0
TELEGRAM_POLL_READ_GRACE = 10.0


def _telegram_get_updates_timeout(timeout: int) -> httpx.Timeout:
    """HTTP timeout for getUpdates: read must outlast the long poll."""
    return httpx.Timeout(
        connect=TELEGRAM_POLL_CONNECT_TIMEOUT,
        read=float(timeout) + TELEGRAM_POLL_READ_GRACE,
        write=TELEGRAM_POLL_CONNECT_TIMEOUT,
        pool=TELEGRAM_POLL_CONNECT_TIMEOUT,
    )


class TelegramApiError(TransportError):
    pass


# --- Rendering neutral messages to Telegram payloads ---


def _escape(value: object) -> str:
    """Escape dynamic text for Telegram's HTML parse mode."""
    return html.escape(str(value), quote=True)


def offer_text(offer: FlightOffer) -> str:
    """One offer rendered as a clickable summary plus a collapsed HTML detail block."""
    summary = (
        f"{_escape(offer.departure_date.isoformat())}｜"
        f"{_escape(offer.airline)}｜來回總價 NT${offer.total_price_twd:,}"
    )
    title = "✈️ 低價機票提醒"
    transfer_tag = transfer_tag_text(offer.stops)
    if transfer_tag:
        title += f" <code>{transfer_tag}</code>"
    if offer.airline_tag:
        title += f" <code>{_escape(offer.airline_tag)}</code>"
    details = "\n".join(
        (
            f"{_escape(offer.origin)} ⇄ {_escape(offer.destination)}",
            (
                f"去程 {_escape(_format_time(offer.departure_time))}–"
                f"{_escape(_format_time(offer.arrival_time))}"
                f"（{_escape(_format_duration(offer.duration_minutes))}）"
            ),
            _escape(format_return_line(offer)),
        )
    )
    return (
        f"{title}\n"
        f'<a href="{_escape(offer.booking_url)}">{summary}</a>\n'
        f"<blockquote expandable>{details}</blockquote>"
    )


def carousel_text(message: CarouselMessage) -> str:
    """All offer blocks rendered as one HTML body."""
    return "\n\n".join(offer_text(offer) for offer in message.offers)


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
        }
    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def _fit_text(text: str) -> str:
    """Telegram counts characters (not UTF-16 code units); truncate if needed."""
    if len(text) <= TELEGRAM_MAX_TEXT_CHARS:
        return text
    return text[: TELEGRAM_MAX_TEXT_CHARS]


def message_payloads(
    messages: tuple[Message, ...],
    *,
    settings_url_factory: Callable[[], str] | None = None,
) -> list[dict[str, object]]:
    """Render neutral messages to Telegram sendMessage payloads.

    Telegram sends one message per call, so each neutral message maps to its
    own payload (no 5-message batch like LINE). Carousel HTML is composed to
    fit and is never truncated mid-markup. When ``settings_url_factory`` is
    supplied, each message gets a freshly minted inline URL button; the
    neutral renderer without a factory keeps its original payload shape.
    """
    if not messages:
        raise TelegramApiError("At least one Telegram message is required.")
    payloads = [_message_payload(message) for message in messages]
    if settings_url_factory is not None:
        for payload in payloads:
            payload["reply_markup"] = _settings_reply_markup(
                settings_url_factory()
            )
    return payloads


def _settings_reply_markup(url: str) -> dict[str, object]:
    return {
        "inline_keyboard": [
            [{"text": TELEGRAM_SETTINGS_BUTTON_TEXT, "url": url}]
        ]
    }


# --- Composition (applying Telegram limits to a search outcome) ---


def compose_telegram(outcome: SearchOutcome) -> tuple[Message, ...]:
    """Compose neutral messages from a results outcome for Telegram.

    Caps offers at 25 total across at most 5 messages with at most 5 offers
    per message. Each message is filtered and trimmed so its rendered HTML
    stays within Telegram's 4096-character budget. When every offer is
    dropped, returns a warning ``StatusMessage``.
    """
    if outcome.status != "results":
        return ()
    top = tuple(outcome.offers[:TELEGRAM_MAX_OFFERS])
    if not top:
        return ()
    deliverable_list: list[FlightOffer] = []
    for offer in top:
        if len(offer_text(offer)) <= TELEGRAM_MAX_TEXT_CHARS:
            deliverable_list.append(offer)
            continue
        compact = compact_offer_airline_tag(offer)
        if (
            compact is not offer
            and len(offer_text(compact)) <= TELEGRAM_MAX_TEXT_CHARS
        ):
            deliverable_list.append(compact)
    deliverable = tuple(deliverable_list)
    dropped = len(top) - len(deliverable)
    pages, loop_dropped = paginate_with_tail_degradation(
        deliverable,
        per_page=TELEGRAM_OFFERS_PER_MESSAGE,
        max_pages=TELEGRAM_MAX_MESSAGES,
        page_fits=lambda page: (
            len(carousel_text(CarouselMessage(offers=page)))
            <= TELEGRAM_MAX_TEXT_CHARS
        ),
        degrade_item=compact_offer_airline_tag,
    )
    dropped += loop_dropped
    if not pages:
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
    return tuple(
        CarouselMessage(offers=page, failed_dates=outcome.failed_dates)
        for page in pages
    )


class HttpTelegramClient:
    def __init__(
        self,
        bot_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        settings_url_factory: Callable[[str], str] | None = None,
    ) -> None:
        self.bot_token = bot_token.strip()
        self._settings_url_factory = settings_url_factory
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
            "allowed_updates": ["message", "callback_query"],
        }
        if offset:
            params["offset"] = offset
        try:
            response = await self._client.post(
                "getUpdates",
                json=params,
                timeout=_telegram_get_updates_timeout(timeout),
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise TelegramApiError(
                f"Telegram getUpdates failed: {self._safe_error(error)}"
            ) from None
        data = response.json()
        result = data.get("result")
        return result if isinstance(result, list) else []

    async def answer_callback_query(self, callback_query_id: str) -> None:
        await self._post(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id},
        )

    async def _send(self, chat_id: str, messages: tuple[Message, ...]) -> None:
        if not chat_id:
            raise TelegramApiError(
                "Telegram recipient chat id is required for settings links."
            )
        if self._settings_url_factory is None:
            raise TelegramApiError(
                "Telegram settings URL factory is not configured."
            )
        payloads = message_payloads(
            messages,
            settings_url_factory=lambda: self._settings_url_factory(chat_id),
        )
        for payload in payloads:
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
    ignored (matching LINE's silent behaviour). Inline keyboard callbacks are
    accepted only from private chats with valid ids/data. ``settings`` is
    retained for call-site compatibility and future per-channel parsing
    options.
    """
    callback = update.get("callback_query")
    if callback is not None:
        if not isinstance(callback, dict):
            return None
        callback_id = callback.get("id")
        sender = callback.get("from")
        data = callback.get("data")
        message = callback.get("message")
        if not isinstance(callback_id, str) or not callback_id.strip():
            return None
        if not isinstance(sender, dict):
            return None
        sender_id = sender.get("id")
        if (
            sender_id is None
            or isinstance(sender_id, bool)
            or not str(sender_id).strip()
        ):
            return None
        if not isinstance(data, str) or not data:
            return None
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("type") != "private":
            return None
        chat_id = chat.get("id")
        if (
            chat_id is None
            or isinstance(chat_id, bool)
            or not str(chat_id).strip()
        ):
            return None
        message_id = message.get("message_id")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            return None
        user_id = str(chat_id)
        return InboundEvent(
            recipient=Recipient(TELEGRAM_CHANNEL, user_id),
            target=ReplyTarget(user_id, channel=TELEGRAM_CHANNEL),
            kind="callback",
            callback_query_id=callback_id.strip(),
        )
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
