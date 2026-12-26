"""Shared message-composition helpers for the bot channels."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

ItemT = TypeVar("ItemT")

# One search result is composed into at most this many chat messages, each
# carrying at most this many offers (5 * 4 = 20 offers total). LINE and
# Telegram derive their channel constants from these; pricing re-exports
# the product as MAX_RESULT_OFFERS, so the "top 20 offers" cap has exactly
# one literal definition.
OFFERS_PER_MESSAGE = 5
MAX_COMPOSE_MESSAGES = 4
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


def paginate_with_tail_degradation(
    items: Sequence[ItemT],
    *,
    per_page: int,
    max_pages: int,
    page_fits: Callable[[tuple[ItemT, ...]], bool],
) -> tuple[list[tuple[ItemT, ...]], int]:
    """Split items into pages, dropping tail items when a page overflows.

    Walks ``items`` in ``per_page`` chunks for at most ``max_pages`` pages.
    When a chunk does not fit, items are popped from the tail until it
    does; the first page that had to drop ends pagination so the result
    stays a cheapest-first prefix. Returns ``(pages, dropped)`` where
    ``dropped`` counts the popped items plus everything after the
    degraded page.
    """
    pages: list[tuple[ItemT, ...]] = []
    dropped = 0
    for start in range(0, len(items), per_page):
        if len(pages) >= max_pages:
            break
        original = list(items[start : start + per_page])
        chunk = list(original)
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
