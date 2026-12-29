"""Supported flight sources and display labels.

Internal/API values are canonical lowercase identifiers. Offer ``source``
fields and user-facing copy use the display labels (Google Flights /
Skyscanner), with a safe fallback for legacy or unknown values.
"""

from __future__ import annotations

from typing import Literal

SOURCE_GOOGLE = "google"
SOURCE_SKYSCANNER = "skyscanner"
Source = Literal["google", "skyscanner"]
DEFAULT_SOURCE: Source = SOURCE_SKYSCANNER
SUPPORTED_SOURCES: tuple[str, ...] = (SOURCE_SKYSCANNER, SOURCE_GOOGLE)
SOURCE_LABELS: dict[str, str] = {
    SOURCE_GOOGLE: "Google Flights",
    SOURCE_SKYSCANNER: "Skyscanner",
}
OFFER_SOURCE_FALLBACK_LABEL = "Google Flights"
SOURCE_ERROR = "機票來源需為 Google Flights 或 Skyscanner。"


def normalize_source(value: object) -> str:
    """Return a canonical lowercase source id or raise ValueError."""
    if not isinstance(value, str):
        raise ValueError("source must be a string")
    normalized = value.strip().lower()
    if normalized not in SUPPORTED_SOURCES:
        raise ValueError("unsupported source")
    return normalized


def offer_source_label(value: object) -> str:
    """Return display copy for an offer's source, with legacy fallback."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return OFFER_SOURCE_FALLBACK_LABEL
