from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..models import FlightOffer


@dataclass(frozen=True)
class LineDatePickerAction:
    """A LINE native date-picker quick-reply action attached to a message."""

    label: str
    data: str
    mode: str = "date"
    initial: date | None = None
    min_date: date | None = None
    max_date: date | None = None


@dataclass(frozen=True)
class LineMenu:
    """A LINE-only interactive button menu rendered as a Flex bubble."""

    title: str
    body: str
    buttons: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class StatusMessage:
    """A plain-text status message (channel-neutral).

    ``reply_markup`` is an optional Telegram-only payload (ForceReply,
    ReplyKeyboardMarkup, ReplyKeyboardRemove); other channels ignore it.
    ``line_date_picker`` is an optional LINE-only quick-reply action.
    ``line_menu`` is an optional LINE-only Flex button menu.
    """

    text: str
    reply_markup: dict[str, object] | None = None
    line_date_picker: LineDatePickerAction | None = None
    line_menu: LineMenu | None = None


@dataclass(frozen=True)
class CarouselMessage:
    """A list of flight offers to display (channel-neutral).

    Carries up to one message's offer list without applying channel
    truncation; each channel adapter applies its own limits when rendering.
    """

    offers: tuple[FlightOffer, ...]
    failed_dates: tuple[date, ...] = ()


Message = StatusMessage | CarouselMessage
