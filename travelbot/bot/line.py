from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from typing import Callable
from urllib.parse import urlsplit

import httpx

from ..models import FlightOffer, SearchOutcome
from ..sources import offer_source_label
from .base import ReplyTarget, TransportError
from .compose import (
    MAX_COMPOSE_MESSAGES as CAROUSEL_MAX_MESSAGES,
    OFFERS_PER_MESSAGE as CAROUSEL_OFFERS_PER_MESSAGE,
    _format_duration,
    _format_time,
    compact_offer_airline_tag,
    format_return_line,
    paginate_with_tail_degradation,
)
from .message import (
    CarouselMessage,
    Message,
    StatusMessage,
)
from .rich_menu import (
    RICH_MENU_NAME,
    RichMenuAssetError,
    build_rich_menu_payload,
    load_rich_menu_image,
)
from .texts import transfer_tag_text

logger = logging.getLogger(__name__)

# LINE Messaging API limits.
LINE_MAX_TEXT_UNITS = 5000
LINE_MAX_MESSAGE_OBJECTS = 5
# LINE Flex Message limits (official reference): altText max 1,500 characters,
# carousel container JSON max 50 KB, URI-action uri max 10,000 characters.
LINE_MAX_ALT_TEXT_UNITS = 1500
LINE_MAX_FLEX_JSON_BYTES = 50 * 1024
LINE_MAX_URI_CHARS = 10_000
LINE_QUERY_BUTTON_LABEL = "立即查詢"
LINE_SETTINGS_BUTTON_LABEL = "設定"
LINE_HELP_BUTTON_LABEL = "開啟設定"
# Derived from the shared composition cap (see bot.compose); the product
# definition keeps the invariant below easy to check.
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
        *,
        settings_url_factory: Callable[[str], str] | None = None,
    ) -> None:
        self.channel_access_token = channel_access_token
        self._settings_url_factory = settings_url_factory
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

    def _render_for_user(
        self, user_id: str, messages: tuple[Message, ...]
    ) -> list[dict[str, object]]:
        if not user_id:
            raise LineApiError("LINE recipient userId is required for settings links.")
        if self._settings_url_factory is None:
            raise LineApiError("LINE settings URL factory is not configured.")
        return _message_objects(
            messages,
            settings_url_factory=lambda: self._settings_url_factory(user_id),
        )

    async def reply(
        self, target: ReplyTarget, messages: tuple[Message, ...]
    ) -> None:
        if not target.user_id:
            raise LineApiError("LINE reply target is missing userId.")
        objects = self._render_for_user(target.user_id, messages)
        await self._post(
            "/v2/bot/message/reply",
            {"replyToken": target.key, "messages": objects},
        )

    async def push(self, user: str, messages: tuple[Message, ...]) -> None:
        if not user:
            raise LineApiError("LINE recipient is not configured.")
        objects = self._render_for_user(user, messages)
        await self._post(
            "/v2/bot/message/push",
            {"to": user, "messages": objects},
        )

    async def ensure_default_rich_menu(self) -> str:
        """Ensure the bundled two-button rich menu exists and is the default.

        Lists rich menus by name for idempotency. A missing menu is created,
        its PNG image uploaded to the data API host, then set as the default
        for all users. If upload or set-default fails for a newly created
        menu, best-effort DELETE prevents leaving an orphan; an existing
        same-name menu is never deleted.
        """
        if not self.channel_access_token:
            raise LineApiError("LINE_CHANNEL_ACCESS_TOKEN is not configured.")
        try:
            image = load_rich_menu_image()
        except RichMenuAssetError as error:
            raise LineApiError(str(error)) from error

        listed = await self._request_json("GET", "/v2/bot/richmenu/list")
        richmenus = listed.get("richmenus")
        if not isinstance(richmenus, list):
            raise LineApiError("LINE rich menu list response is invalid.")
        existing_id: str | None = None
        for item in richmenus:
            if not isinstance(item, dict):
                continue
            if item.get("name") != RICH_MENU_NAME:
                continue
            candidate = item.get("richMenuId")
            if isinstance(candidate, str) and candidate:
                existing_id = candidate
                break
        if existing_id is not None:
            await self._request_raw(
                "POST", f"/v2/bot/user/all/richmenu/{existing_id}"
            )
            return existing_id

        created = await self._request_json(
            "POST",
            "/v2/bot/richmenu",
            json_body=build_rich_menu_payload(),
            content_type="application/json",
        )
        rich_menu_id = created.get("richMenuId")
        if not isinstance(rich_menu_id, str) or not rich_menu_id:
            raise LineApiError(
                "LINE create rich menu response is missing richMenuId."
            )
        try:
            await self._request_raw(
                "POST",
                f"https://api-data.line.me/v2/bot/richmenu/{rich_menu_id}/content",
                content=image,
                content_type="image/png",
            )
            await self._request_raw(
                "POST", f"/v2/bot/user/all/richmenu/{rich_menu_id}"
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                self._delete_rich_menu_quietly(rich_menu_id)
            )
            raise
        except Exception:
            await self._delete_rich_menu_quietly(rich_menu_id)
            raise
        return rich_menu_id

    async def _delete_rich_menu_quietly(self, rich_menu_id: str) -> None:
        try:
            await self._request_raw(
                "DELETE", f"/v2/bot/richmenu/{rich_menu_id}"
            )
        except Exception:
            logger.warning(
                "Could not delete orphan LINE rich menu %s.",
                rich_menu_id,
                exc_info=True,
            )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: object | None = None,
        content_type: str | None = None,
    ) -> dict[str, object]:
        response = await self._request_raw(
            method,
            path,
            json_body=json_body,
            content_type=content_type,
        )
        try:
            data = response.json()
        except ValueError as error:
            raise LineApiError("LINE API returned invalid JSON.") from error
        if not isinstance(data, dict):
            raise LineApiError("LINE API returned an invalid JSON object.")
        return data

    async def _request_raw(
        self,
        method: str,
        url: str,
        *,
        json_body: object | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
    ) -> httpx.Response:
        if not self.channel_access_token:
            raise LineApiError("LINE_CHANNEL_ACCESS_TOKEN is not configured.")
        headers = {
            "Authorization": f"Bearer {self.channel_access_token}",
        }
        if content_type is not None:
            headers["Content-Type"] = content_type
        try:
            response = await self._client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                content=content,
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise LineApiError(f"LINE API request failed: {error}") from error
        return response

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


def _offer_detail_lines(offer: FlightOffer) -> tuple[str, ...]:
    source_label = offer_source_label(offer.source)
    return (
        f"{offer.origin} ⇄ {offer.destination}｜{offer.airline}",
        (
            f"去程 {offer.departure_date.isoformat()}｜"
            f"{_format_time(offer.departure_time)}–{_format_time(offer.arrival_time)}"
            f"（{_format_duration(offer.duration_minutes)}）"
        ),
        format_return_line(offer),
        f"來回總價 NT${offer.total_price_twd:,}",
        f"來回總價含稅／費，回程航班明細以 {source_label} 為準",
        f"來源：{source_label}｜查詢：{offer.queried_at.strftime('%Y-%m-%d %H:%M')}",
    )


def _bubble_text(text: str, **options: object) -> dict[str, object]:
    return {"type": "text", "text": text, "wrap": True, **options}


def _offer_tag_box(text: str) -> dict[str, object]:
    return {
        "type": "box",
        "layout": "vertical",
        "cornerRadius": "4px",
        "backgroundColor": "#FFF3CD",
        "paddingAll": "2px",
        "paddingStart": "6px",
        "paddingEnd": "6px",
        "contents": [
            _bubble_text(
                text,
                size="xs",
                color="#8A5A00",
                weight="bold",
            )
        ],
    }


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
    transfer_tag = transfer_tag_text(offer.stops)
    if transfer_tag:
        # Keep the existing layout: title + transfer tag on one row.
        header_contents: list[dict[str, object]] = [
            {
                "type": "box",
                "layout": "horizontal",
                "alignItems": "center",
                "spacing": "sm",
                "contents": [
                    _bubble_text(
                        "✈️ 低價機票提醒", weight="bold", size="lg"
                    ),
                    _offer_tag_box(transfer_tag),
                ],
            }
        ]
    else:
        header_contents = [
            _bubble_text("✈️ 低價機票提醒", weight="bold", size="lg"),
        ]
    if offer.airline_tag:
        header_contents.append(
            {
                "type": "box",
                "layout": "horizontal",
                "contents": [_offer_tag_box(offer.airline_tag)],
            }
        )
    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "contents": header_contents,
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
                        "label": f"查看 {offer_source_label(offer.source)}",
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


def build_line_help_bubble(text: str, uri: str) -> dict[str, object]:
    """A Flex bubble with help copy and the settings-page URI button."""
    return {
        "type": "bubble",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                _bubble_text(text),
                {
                    "type": "button",
                    "style": "primary",
                    "action": {
                        "type": "uri",
                        "label": LINE_HELP_BUTTON_LABEL,
                        "uri": _line_uri(uri),
                    },
                },
            ],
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


def _line_uri(uri: str) -> str:
    if not isinstance(uri, str) or not uri or len(uri) > LINE_MAX_URI_CHARS:
        raise LineApiError(
            "LINE URI action requires an https:// URL within the length limit."
        )
    if any(ch.isspace() or ch == "\\" for ch in uri):
        raise LineApiError(
            "LINE URI action requires an https:// URL within the length limit."
        )
    try:
        parts = urlsplit(uri)
    except ValueError as error:
        raise LineApiError(
            "LINE URI action requires an https:// URL within the length limit."
        ) from error
    if parts.scheme.lower() != "https" or not parts.netloc:
        raise LineApiError(
            "LINE URI action requires an https:// URL within the length limit."
        )
    return uri


def _quick_reply(settings_uri: str) -> dict[str, object]:
    return {
        "items": [
            {
                "type": "action",
                "action": {
                    "type": "message",
                    "label": LINE_QUERY_BUTTON_LABEL,
                    "text": "/result",
                },
            },
            {
                "type": "action",
                "action": {
                    "type": "uri",
                    "label": LINE_SETTINGS_BUTTON_LABEL,
                    "uri": _line_uri(settings_uri),
                },
            },
        ]
    }


def _render_carousel(message: CarouselMessage) -> dict[str, object]:
    bubbles = tuple(build_offer_bubble(offer) for offer in message.offers)
    return build_offer_carousel(bubbles)


def _message_object(
    message: Message, *, settings_uri: str
) -> dict[str, object]:
    if isinstance(message, StatusMessage):
        if message.line_help_uri is not None:
            bubble = build_line_help_bubble(
                message.text, message.line_help_uri
            )
            if not flex_payload_fits(bubble):
                raise LineApiError(
                    "LINE flex message exceeds the 50 KB JSON limit."
                )
            return {
                "type": "flex",
                "altText": _line_alt_text(message.text),
                "contents": bubble,
                "quickReply": _quick_reply(settings_uri),
            }
        return {
            "type": "text",
            "text": _line_text(message.text),
            "quickReply": _quick_reply(settings_uri),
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
            "quickReply": _quick_reply(settings_uri),
        }
    raise TypeError(f"Unsupported message type: {type(message).__name__}")


def _message_objects(
    messages: tuple[Message, ...],
    *,
    settings_url_factory: Callable[[], str] | None = None,
) -> list[dict[str, object]]:
    if not messages:
        raise LineApiError("At least one LINE message is required.")
    if len(messages) > LINE_MAX_MESSAGE_OBJECTS:
        raise LineApiError(
            f"A LINE request cannot contain more than {LINE_MAX_MESSAGE_OBJECTS} messages."
        )
    if settings_url_factory is None:
        raise LineApiError("LINE settings URL factory is required.")
    return [
        _message_object(message, settings_uri=settings_url_factory())
        for message in messages
    ]


# --- Composition (applying LINE limits to a search outcome) ---


def compose_carousel(outcome: SearchOutcome) -> tuple[Message, ...]:
    """Compose neutral messages from a results outcome.

    Applies LINE URI-length, Flex-size, per-message offer and message count
    limits so the pipeline never produces content LINE would reject. Returns
    1-5 ``CarouselMessage`` pages (at most 5 offers each), or an oversized
    warning ``StatusMessage`` when every offer is dropped.

    Invariant: ``CAROUSEL_MAX_OFFERS`` must equal
    ``CAROUSEL_OFFERS_PER_MESSAGE * CAROUSEL_MAX_MESSAGES`` — it pre-slices
    the input so the paginator's max-pages guard never has to truncate.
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

    def flex_page_fits(page: tuple[FlightOffer, ...]) -> bool:
        return flex_payload_fits(
            build_offer_carousel(tuple(build_offer_bubble(offer) for offer in page))
        )

    offer_pages, loop_dropped = paginate_with_tail_degradation(
        top,
        per_page=CAROUSEL_OFFERS_PER_MESSAGE,
        max_pages=CAROUSEL_MAX_MESSAGES,
        page_fits=flex_page_fits,
        degrade_item=compact_offer_airline_tag,
    )
    dropped += loop_dropped

    if not offer_pages:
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
    return tuple(
        CarouselMessage(offers=page, failed_dates=outcome.failed_dates)
        for page in offer_pages
    )
