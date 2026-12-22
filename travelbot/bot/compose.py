"""Shared message-composition helpers for the bot channels."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

ItemT = TypeVar("ItemT")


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
