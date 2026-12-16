from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..models import FlightOffer


@dataclass(frozen=True)
class StatusMessage:
    """A plain-text status message (channel-neutral)."""

    text: str


@dataclass(frozen=True)
class CarouselMessage:
    """A list of flight offers to display (channel-neutral).

    Carries the full offer list without applying any channel truncation; each
    channel adapter applies its own limits when rendering.
    """

    offers: tuple[FlightOffer, ...]
    failed_dates: tuple[date, ...] = ()


Message = StatusMessage | CarouselMessage
