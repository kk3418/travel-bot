from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from datetime import date

import httpx

from ..models import FlightOffer, SearchOutcome
from .base import ReplyTarget, TransportError
from .commands import LINE_COMMAND_BUTTONS
from .message import (
    CarouselMessage,
    LineDatePickerAction,
    LineMenu,
    Message,
    StatusMessage,
)

logger = logging.getLogger(__name__)

# LINE Messaging API limits.
LINE_MAX_TEXT_UNITS = 5000
LINE_MAX_MESSAGE_OBJECTS = 5
# LINE Flex Message limits (official reference): altText max 1,500 characters,
# carousel container JSON max 50 KB, URI-action uri max 10,000 characters.
LINE_MAX_ALT_TEXT_UNITS = 1500
LINE_MAX_FLEX_JSON_BYTES = 50 * 1024
LINE_MAX_URI_CHARS = 10_000
LINE_DATEPICKER_MAX_LABEL_UNITS = 20
LINE_DATEPICKER_MAX_DATA_CHARS = 300
LINE_DATEPICKER_MIN_DATE = date(1900, 1, 1)
LINE_DATEPICKER_MAX_DATE = date(2100, 12, 31)
# Interactive date-setting flow (moved from service.py). The start picker tops
# out one day before the return picker so a latest-possible start can still
# get a return date inside the supported range.
_LINE_INTERACTIVE_MIN_DATE = LINE_DATEPICKER_MIN_DATE
_LINE_INTERACTIVE_MAX_START_DATE = date(2100, 12, 30)
_LINE_INTERACTIVE_MAX_END_DATE = LINE_DATEPICKER_MAX_DATE
_LINE_DATES_START_PICKER_DATA = "line_settings:dates_start"
_LINE_DATES_END_PICKER_DATA = "line_settings:dates_end"
_LINE_DATES_START_PICKER_LABEL = "選擇出發日期"
_LINE_DATES_END_PICKER_LABEL = "選擇回程日期"
# One search result is split into at most this many LINE flex messages, each
# with at most this many offer bubbles (5 * 4 = 20 offers total).
CAROUSEL_OFFERS_PER_MESSAGE = 5
CAROUSEL_MAX_MESSAGES = 4
CAROUSEL_MAX_OFFERS = CAROUSEL_OFFERS_PER_MESSAGE * CAROUSEL_MAX_MESSAGES

OVERSIZED_OFFER_WARNING = (
    "{count} 筆機票因訂票連結超過 LINE 長度限制，已略過。"
)


def utf16_code_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


class LineApiError(TransportError):
    pass


def verify_signature(body: bytes, signature: str, channel_secret: str) -> bool:
    """Verify LINE's HMAC-SHA256 signature over the original request bytes."""
    if not channel_secret or not signature:
        return False
    digest = hmac.new(
        channel_secret.encode("utf-8"), body, hashlib.sha256
    ).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


class HttpLineClient:
    def __init__(
        self,
        channel_access_token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.channel_access_token = channel_access_token
        self._client = httpx.AsyncClient(
            base_url="https://api.line.me",
            # Keep enough headroom to use LINE reply tokens before expiry.
            timeout=httpx.Timeout(10.0),
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.channel_access_token)

    def compose(self, outcome: SearchOutcome) -> tuple[Message, ...]:
        return compose_carousel(outcome)

    async def reply(
        self, target: ReplyTarget, messages: tuple[Message, ...]
    ) -> None:
        objects = _message_objects(messages)
        await self._post(
            "/v2/bot/message/reply",
            {"replyToken": target.key, "messages": objects},
        )

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        if not user:
            raise LineApiError("LINE recipient is not configured.")
        objects = _message_objects(messages)
        await self._post(
            "/v2/bot/message/push",
            {"to": user, "messages": objects},
        )

    async def _post(self, path: str, payload: dict[str, object]) -> None:
        if not self.channel_access_token:
            raise LineApiError("LINE_CHANNEL_ACCESS_TOKEN is not configured.")
        try:
            response = await self._client.post(
                path,
                json=payload,
                headers={"Authorization": f"Bearer {self.channel_access_token}"},
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise LineApiError(f"LINE API request failed: {error}") from error

    async def close(self) -> None:
        await self._client.aclose()


def flex_payload_fits(contents: dict[str, object]) -> bool:
    """True when a flex container fits LINE's per-message JSON limit.

    Matches httpx's ``ensure_ascii=False`` wire serialization.
    """
    serialized = json.dumps(contents, ensure_ascii=False).encode("utf-8")
    return len(serialized) <= LINE_MAX_FLEX_JSON_BYTES


# --- Flex rendering (moved from pricing.py) ---


def _format_time(value: object) -> str:
    return value.strftime("%H:%M")  # type: ignore[union-attr]


def _format_duration(minutes: int) -> str:
    hours, remainder = divmod(minutes, 60)
    if hours and remainder:
        return f"{hours} 小時 {remainder} 分"
    if hours:
        return f"{hours} 小時"
    return f"{remainder} 分"


def _offer_detail_lines(offer: FlightOffer) -> tuple[str, ...]:
    return (
        f"{offer.origin} ⇄ {offer.destination}｜{offer.airline}",
        (
            f"去程 {offer.departure_date.isoformat()}｜"
            f"{_format_time(offer.departure_time)}–{_format_time(offer.arrival_time)}"
            f"（{_format_duration(offer.duration_minutes)}）"
        ),
        f"回程 {offer.return_date.isoformat()}",
        f"來回總價 NT${offer.total_price_twd:,}",
        "來回總價含稅／費，回程航班明細以 Google Flights 為準",
        f"來源：{offer.source}｜查詢：{offer.queried_at.isoformat()}",
    )


def format_offer_text(offer: FlightOffer) -> str:
    """Legacy text layout, kept as the parity reference for tests."""
    return "\n".join(
        (
            "✈️ 低價機票提醒：",
            *_offer_detail_lines(offer),
            f"查看 Google Flights：{offer.booking_url}",
        )
    )


def _bubble_text(text: str, **options: object) -> dict[str, object]:
    return {"type": "text", "text": text, "wrap": True, **options}


def build_offer_bubble(offer: FlightOffer) -> dict[str, object]:
    """One Flex bubble per offer, carrying every text-layout field."""
    (
        route_airline,
        outbound_line,
        return_line,
        total_line,
        disclaimer,
        source_line,
    ) = _offer_detail_lines(offer)
    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                _bubble_text("✈️ 低價機票提醒", weight="bold", size="lg"),
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                _bubble_text(route_airline, weight="bold"),
                _bubble_text(outbound_line),
                _bubble_text(return_line),
                _bubble_text(total_line, weight="bold"),
                _bubble_text(disclaimer, size="xs", color="#999999"),
                _bubble_text(source_line, size="xs", color="#999999"),
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "action": {
                        "type": "uri",
                        "label": "查看 Google Flights",
                        "uri": offer.booking_url,
                    },
                }
            ],
        },
    }


def build_offer_carousel(
    bubbles: tuple[dict[str, object], ...],
) -> dict[str, object]:
    return {"type": "carousel", "contents": list(bubbles)}


def build_line_menu_bubble(menu: LineMenu) -> dict[str, object]:
    """A Flex bubble with a title, body text and one button per menu action."""
    contents: list[dict[str, object]] = [
        _bubble_text(menu.title, weight="bold", size="lg"),
        _bubble_text(menu.body),
    ]
    for label, command in menu.buttons:
        contents.append(
            {
                "type": "button",
                "style": "secondary",
                "action": {
                    "type": "message",
                    "label": label,
                    "text": command,
                },
            }
        )
    return {
        "type": "bubble",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": contents,
        },
    }


def carousel_alt_text(offers: tuple[FlightOffer, ...]) -> str:
    """Notification-list text for a carousel; LINE allows 1,500 chars."""
    if not offers:
        raise ValueError("A carousel needs at least one offer.")
    first = offers[0]
    lowest = min(offer.total_price_twd for offer in offers)
    return (
        f"{first.origin} ⇄ {first.destination} 低價機票提醒："
        f"{len(offers)} 筆，最低 NT${lowest:,}"
    )


# --- Rendering neutral messages to LINE message objects ---


def _line_text(text: str) -> str:
    if utf16_code_units(text) > LINE_MAX_TEXT_UNITS:
        raise LineApiError(
            "LINE text message exceeds the 5,000 UTF-16 code-unit limit."
        )
    return text


def _line_alt_text(text: str) -> str:
    if utf16_code_units(text) > LINE_MAX_ALT_TEXT_UNITS:
        raise LineApiError(
            "LINE flex altText exceeds the 1,500 UTF-16 code-unit limit."
        )
    return text


def _date_picker_action(action: LineDatePickerAction) -> dict[str, object]:
    if action.mode != "date":
        raise LineApiError("LINE date picker mode must be 'date'.")
    if (
        not isinstance(action.label, str)
        or not action.label.strip()
        or utf16_code_units(action.label) > LINE_DATEPICKER_MAX_LABEL_UNITS
    ):
        raise LineApiError(
            "LINE date picker label must be 1-20 characters."
        )
    if (
        not isinstance(action.data, str)
        or not action.data
        or len(action.data) > LINE_DATEPICKER_MAX_DATA_CHARS
    ):
        raise LineApiError(
            "LINE date picker data must be 1-300 characters."
        )
    for value in (action.initial, action.min_date, action.max_date):
        if value is not None and not (
            LINE_DATEPICKER_MIN_DATE <= value <= LINE_DATEPICKER_MAX_DATE
        ):
            raise LineApiError(
                "LINE date picker date is outside the supported range."
            )
    if (
        action.min_date is not None
        and action.max_date is not None
        and action.min_date >= action.max_date
    ):
        raise LineApiError(
            "LINE date picker max date must be after min date."
        )
    if action.initial is not None:
        if action.min_date is not None and action.initial < action.min_date:
            raise LineApiError(
                "LINE date picker initial date must not be before min date."
            )
        if action.max_date is not None and action.initial > action.max_date:
            raise LineApiError(
                "LINE date picker initial date must not be after max date."
            )
    payload: dict[str, object] = {
        "type": "datetimepicker",
        "label": action.label,
        "data": action.data,
        "mode": action.mode,
    }
    if action.initial is not None:
        payload["initial"] = action.initial.isoformat()
    if action.min_date is not None:
        payload["min"] = action.min_date.isoformat()
    if action.max_date is not None:
        payload["max"] = action.max_date.isoformat()
    return payload


def _quick_reply(
    date_picker: LineDatePickerAction | None = None,
) -> dict[str, object]:
    items: list[dict[str, object]] = [
        {
            "type": "action",
            "action": {
                "type": "message",
                "label": label,
                "text": text,
            },
        }
        for label, text in LINE_COMMAND_BUTTONS
    ]
    if date_picker is not None:
        items.insert(
            1,
            {
                "type": "action",
                "action": _date_picker_action(date_picker),
            },
        )
    return {"items": items}


def _render_carousel(message: CarouselMessage) -> dict[str, object]:
    bubbles = tuple(build_offer_bubble(offer) for offer in message.offers)
    return build_offer_carousel(bubbles)


def _message_object(message: Message) -> dict[str, object]:
    if isinstance(message, StatusMessage):
        if message.line_menu is not None:
            bubble = build_line_menu_bubble(message.line_menu)
            if not flex_payload_fits(bubble):
                raise LineApiError(
                    "LINE flex message exceeds the 50 KB JSON limit."
                )
            return {
                "type": "flex",
                "altText": _line_alt_text(message.text),
                "contents": bubble,
                "quickReply": _quick_reply(),
            }
        return {
            "type": "text",
            "text": _line_text(message.text),
            "quickReply": _quick_reply(message.line_date_picker),
        }
    if isinstance(message, CarouselMessage):
        carousel = _render_carousel(message)
        if not flex_payload_fits(carousel):
            raise LineApiError(
                "LINE flex message exceeds the 50 KB carousel JSON limit."
            )
        return {
            "type": "flex",
            "altText": _line_alt_text(carousel_alt_text(message.offers)),
            "contents": carousel,
            "quickReply": _quick_reply(),
        }
    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def _message_objects(messages: tuple[Message, ...]) -> list[dict[str, object]]:
    if not messages:
        raise LineApiError("At least one LINE message is required.")
    if len(messages) > LINE_MAX_MESSAGE_OBJECTS:
        raise LineApiError(
            f"A LINE request cannot contain more than {LINE_MAX_MESSAGE_OBJECTS} messages."
        )
    return [_message_object(message) for message in messages]


# --- Composition (applying LINE limits to a search outcome) ---


def compose_carousel(outcome: SearchOutcome) -> tuple[Message, ...]:
    """Compose neutral messages from a results outcome.

    Applies LINE URI-length, Flex-size, per-message offer and message count
    limits so the pipeline never produces content LINE would reject. Returns
    1-4 ``CarouselMessage`` pages (at most 5 offers each), or an oversized
    warning ``StatusMessage`` when every offer is dropped.
    """
    deliverable = [
        offer
        for offer in outcome.offers
        if len(offer.booking_url) <= LINE_MAX_URI_CHARS
    ]
    dropped = len(outcome.offers) - len(deliverable)
    top = tuple(deliverable[:CAROUSEL_MAX_OFFERS])
    if not top:
        return (
            StatusMessage(
                OVERSIZED_OFFER_WARNING.format(count=dropped or len(outcome.offers))
            ),
        )

    selected: list[FlightOffer] = []
    for start in range(0, len(top), CAROUSEL_OFFERS_PER_MESSAGE):
        if len(selected) >= CAROUSEL_MAX_OFFERS:
            break
        original = list(top[start : start + CAROUSEL_OFFERS_PER_MESSAGE])
        chunk = list(original)
        while chunk and not flex_payload_fits(
            build_offer_carousel(
                tuple(build_offer_bubble(offer) for offer in chunk)
            )
        ):
            chunk.pop()
            dropped += 1
        if len(chunk) < len(original):
            # Tail degradation: stop once a page has to drop offers so the
            # result remains a cheapest-first prefix.
            dropped += max(
                0, len(top) - (start + len(original))
            )
            if chunk:
                selected.extend(chunk)
            break
        selected.extend(chunk)

    if not selected:
        return (
            StatusMessage(
                OVERSIZED_OFFER_WARNING.format(
                    count=dropped or len(outcome.offers)
                )
            ),
        )
    if dropped:
        logger.warning(
            "Skipped %s offers that did not fit the LINE message limits.",
            dropped,
        )
    pages: list[CarouselMessage] = []
    for start in range(0, len(selected), CAROUSEL_OFFERS_PER_MESSAGE):
        chunk_offers = tuple(selected[start : start + CAROUSEL_OFFERS_PER_MESSAGE])
        if not chunk_offers:
            continue
        pages.append(
            CarouselMessage(
                offers=chunk_offers,
                failed_dates=outcome.failed_dates,
            )
        )
    return tuple(pages)
