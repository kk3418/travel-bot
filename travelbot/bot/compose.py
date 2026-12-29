"""Shared message-composition helpers for the bot channels."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TypeVar

from ..models import FlightOffer
from .texts import CODESHARE_COMPACT_TAG_TEXT

ItemT = TypeVar("ItemT")

# One search result is composed into at most this many chat messages, each
# carrying at most this many offers (5 * 5 = 25 offers total). LINE and
# Telegram derive their channel constants from these; pricing re-exports
# the product as MAX_RESULT_OFFERS, so the "top 25 offers" cap has exactly
# one literal definition.
OFFERS_PER_MESSAGE = 5
MAX_COMPOSE_MESSAGES = 5
MAX_COMPOSED_OFFERS = OFFERS_PER_MESSAGE * MAX_COMPOSE_MESSAGES


def _format_time(value: object) -> str:
    return value.strftime("%H:%M")  # type: ignore[union-attr]


def _format_duration(minutes: int) -> str:
    hours, remainder = divmod(minutes, 60)
    if hours and remainder:
        return f"{hours} 小時 {remainder} 分"
    if hours:
        return f"{hours} 小時"
    return f"{remainder} 分"


def format_return_line(offer: FlightOffer) -> str:
    """Return the shared return-leg line shown by LINE and Telegram.

    Full return times/duration are shown only when all three are present;
    otherwise the line keeps the return date alone so partial data never
    renders guessed durations or empty time ranges.
    """
    line = f"回程 {offer.return_date.isoformat()}"
    departure = offer.return_departure_time
    arrival = offer.return_arrival_time
    duration = offer.return_duration_minutes
    if (
        departure is None
        or arrival is None
        or isinstance(duration, bool)
        or not isinstance(duration, int)
        or duration <= 0
    ):
        return line
    return (
        f"{line}｜{_format_time(departure)}–{_format_time(arrival)}"
        f"（{_format_duration(duration)}）"
    )


def compact_offer_airline_tag(offer: FlightOffer) -> FlightOffer:
    """Return a copy with the compact shared-flight tag ("承攬")."""
    if not offer.airline_tag or offer.airline_tag == CODESHARE_COMPACT_TAG_TEXT:
        return offer
    return replace(offer, airline_tag=CODESHARE_COMPACT_TAG_TEXT)


def paginate_with_tail_degradation(
    items: Sequence[ItemT],
    *,
    per_page: int,
    max_pages: int,
    page_fits: Callable[[tuple[ItemT, ...]], bool],
    degrade_item: Callable[[ItemT], ItemT] | None = None,
) -> tuple[list[tuple[ItemT, ...]], int]:
    """Split items into pages, dropping tail items when a page overflows.

    Walks ``items`` in ``per_page`` chunks for at most ``max_pages`` pages.
    When a chunk does not fit and ``degrade_item`` is provided, the whole
    chunk is retried in degraded form before any item is dropped. Items are
    then popped from the tail until the page fits; the first page that had
    to drop ends pagination so the result stays a cheapest-first prefix.
    Returns ``(pages, dropped)`` where ``dropped`` counts the popped items
    plus everything after the degraded page.
    """
    pages: list[tuple[ItemT, ...]] = []
    dropped = 0
    for start in range(0, len(items), per_page):
        if len(pages) >= max_pages:
            break
        original = list(items[start : start + per_page])
        page = tuple(original)
        if degrade_item is not None and not page_fits(page):
            degraded = tuple(degrade_item(item) for item in original)
            if page_fits(degraded):
                pages.append(degraded)
                continue
            page = degraded
        chunk = list(page)
        while chunk and not page_fits(tuple(chunk)):
            chunk.pop()
            dropped += 1
        if len(chunk) < len(original):
            # Tail degradation: stop once a page has to drop items so the
            # result remains a cheapest-first prefix.
            dropped += max(0, len(items) - (start + len(original)))
            if chunk:
                pages.append(tuple(chunk))
            break
        pages.append(tuple(chunk))
    return pages, dropped
