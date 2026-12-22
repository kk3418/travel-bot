from __future__ import annotations

import asyncio
import calendar
import html
import logging
import re
from datetime import date, datetime, timedelta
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
# One search result is split into at most 4 messages of at most 5 offers each.
TELEGRAM_OFFERS_PER_MESSAGE = 5
TELEGRAM_MAX_MESSAGES = 4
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
    """One offer rendered as a clickable summary plus a collapsed HTML detail block."""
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


def compose_telegram(outcome: SearchOutcome) -> tuple[Message, ...]:
    """Compose neutral messages from a results outcome for Telegram.

    Caps offers at 20 total across at most 4 messages with at most 5 offers
    per message. Each message is filtered and trimmed so its rendered HTML
    stays within Telegram's 4096-character budget. When every offer is
    dropped, returns a warning ``StatusMessage``.
    """
    if outcome.status != "results":
        return ()
    top = tuple(outcome.offers[:TELEGRAM_MAX_OFFERS])
    if not top:
        return ()
    deliverable = tuple(
        offer
        for offer in top
        if len(offer_text(offer)) <= TELEGRAM_MAX_TEXT_CHARS
    )
    dropped = len(top) - len(deliverable)
    pages: list[tuple[FlightOffer, ...]] = []
    for start in range(0, len(deliverable), TELEGRAM_OFFERS_PER_MESSAGE):
        if len(pages) >= TELEGRAM_MAX_MESSAGES:
            break
        original = list(
            deliverable[start : start + TELEGRAM_OFFERS_PER_MESSAGE]
        )
        fitted = list(original)
        while fitted and (
            len(carousel_text(CarouselMessage(offers=tuple(fitted))))
            > TELEGRAM_MAX_TEXT_CHARS
        ):
            fitted.pop()
            dropped += 1
        if len(fitted) < len(original):
            dropped += max(0, len(deliverable) - (start + len(original)))
            if fitted:
                pages.append(tuple(fitted))
            break
        pages.append(tuple(fitted))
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


# --- Interactive setting keyboards (moved from service.py) ---

# Payload that dismisses the reply/inline keyboard after a dates flow ends.
_TELEGRAM_REMOVE_KEYBOARD: dict[str, object] = {"remove_keyboard": True}
_TELEGRAM_DATE_BUTTON_DAYS = 14
_TELEGRAM_CALENDAR_MAX_MONTHS = 12
_TELEGRAM_CALENDAR_NAV_PREFIX = "tgd:n:"
_TELEGRAM_CALENDAR_DAY_PREFIX = "tgd:d:"
_TELEGRAM_CALENDAR_NOOP = "tgd:x"
_TELEGRAM_CALENDAR_WEEKDAYS = ("日", "一", "二", "三", "四", "五", "六")


def _force_reply_markup(placeholder: str) -> dict[str, object]:
    return {
        "force_reply": True,
        "input_field_placeholder": placeholder,
    }


def _telegram_date_keyboard(start_date: date) -> dict[str, object]:
    buttons: list[dict[str, str]] = []
    for offset in range(_TELEGRAM_DATE_BUTTON_DAYS):
        try:
            value = start_date + timedelta(days=offset)
        except OverflowError:
            break
        buttons.append({"text": value.isoformat()})
    rows = [buttons[index : index + 4] for index in range(0, len(buttons), 4)]
    return {
        "keyboard": rows,
        "one_time_keyboard": True,
        "resize_keyboard": True,
    }


def _add_calendar_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) + months
    year, month_zero = divmod(total, 12)
    month = month_zero + 1
    if year < 1 or year > 9999:
        raise OverflowError("resulting date is out of range")
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _calendar_month(day: date) -> date:
    return date(day.year, day.month, 1)


def _shift_calendar_month(month: date, delta: int) -> date:
    try:
        return _add_calendar_months(month, delta)
    except (OverflowError, ValueError):
        return month


def _parse_calendar_month(data: str) -> date | None:
    if not data.startswith(_TELEGRAM_CALENDAR_NAV_PREFIX):
        return None
    raw = data[len(_TELEGRAM_CALENDAR_NAV_PREFIX) :]
    match = re.fullmatch(r"(\d{4})-(\d{2})", raw)
    if match is None:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    try:
        return date(year, month, 1)
    except ValueError:
        return None


def _parse_calendar_day(data: str) -> date | None:
    if not data.startswith(_TELEGRAM_CALENDAR_DAY_PREFIX):
        return None
    raw = data[len(_TELEGRAM_CALENDAR_DAY_PREFIX) :]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _telegram_calendar_button(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


def _telegram_calendar_keyboard(today: date, view_month: date) -> dict[str, object]:
    max_date = _add_calendar_months(today, _TELEGRAM_CALENDAR_MAX_MONTHS)
    view = _calendar_month(view_month)
    prev_month = _shift_calendar_month(view, -1)
    next_month = _shift_calendar_month(view, 1)
    rows: list[list[dict[str, str]]] = [
        [
            _telegram_calendar_button(
                "◀",
                f"{_TELEGRAM_CALENDAR_NAV_PREFIX}{prev_month:%Y-%m}",
            ),
            _telegram_calendar_button(
                f"{view.year}年{view.month}月", _TELEGRAM_CALENDAR_NOOP
            ),
            _telegram_calendar_button(
                "▶",
                f"{_TELEGRAM_CALENDAR_NAV_PREFIX}{next_month:%Y-%m}",
            ),
        ],
        [
            _telegram_calendar_button(weekday, _TELEGRAM_CALENDAR_NOOP)
            for weekday in _TELEGRAM_CALENDAR_WEEKDAYS
        ],
    ]
    first_weekday = (calendar.weekday(view.year, view.month, 1) + 1) % 7
    cells = [
        _telegram_calendar_button("·", _TELEGRAM_CALENDAR_NOOP)
        for _ in range(first_weekday)
    ]
    days_in_month = calendar.monthrange(view.year, view.month)[1]
    for day in range(1, days_in_month + 1):
        current = date(view.year, view.month, day)
        if today <= current <= max_date:
            data = f"{_TELEGRAM_CALENDAR_DAY_PREFIX}{current.isoformat()}"
        else:
            data = _TELEGRAM_CALENDAR_NOOP
        cells.append(_telegram_calendar_button(str(day), data))
    while len(cells) % 7:
        cells.append(_telegram_calendar_button("·", _TELEGRAM_CALENDAR_NOOP))
    for index in range(0, len(cells), 7):
        rows.append(cells[index : index + 7])
    return {"inline_keyboard": rows}


def _telegram_airline_keyboard(codes: tuple[str, ...]) -> dict[str, object]:
    buttons = [
        {"text": f"/airlines toggle {code}"} for code in codes
    ] + [
        {"text": "/airlines add"},
        {"text": "/airlines reset"},
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    return {
        "keyboard": rows,
        "one_time_keyboard": True,
        "resize_keyboard": True,
    }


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

    async def edit_message_reply_markup(
        self,
        chat_id: str,
        message_id: int,
        reply_markup: dict[str, object],
    ) -> None:
        await self._post(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": reply_markup,
            },
        )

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
            callback_message_id=message_id,
            callback_data=data,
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
