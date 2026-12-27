from __future__ import annotations

from datetime import datetime
from typing import Protocol

from .models import DateSearchResult, SearchCriteria


class FlightSourceNotConfigured(RuntimeError):
    """No live flight provider is configured."""


class FlightProviderError(RuntimeError):
    """A configured provider failed to complete a search."""


class FlightProvider(Protocol):
    @property
    def configured(self) -> bool: ...

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]: ...


class UnconfiguredFlightProvider:
    """Default provider used only when no source is configured."""

    @property
    def configured(self) -> bool:
        return False

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]:
        raise FlightSourceNotConfigured("No flight source is configured.")
