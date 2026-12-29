from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..models import FlightOffer


@dataclass(frozen=True)
class StatusMessage:
    """A plain-text status message (channel-neutral).

    ``reply_markup`` is an optional Telegram-only payload passthrough used by
    the neutral renderer; production settings-page buttons are attached by
    ``HttpTelegramClient`` when sending. ``line_help_uri`` is an optional
    LINE-only settings-page link rendered as a Flex button (used by ``/help``
    so desktop LINE can open the page).
    """

    text: str
    reply_markup: dict[str, object] | None = None
    line_help_uri: str | None = None


@dataclass(frozen=True)
class CarouselMessage:
    """A list of flight offers to display (channel-neutral).

    Carries up to one message's offer list without applying channel
    truncation; each channel adapter applies its own limits when rendering.
    """

    offers: tuple[FlightOffer, ...]
    failed_dates: tuple[date, ...] = ()


Message = StatusMessage | CarouselMessage
