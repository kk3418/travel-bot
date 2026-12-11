from __future__ import annotations

from datetime import datetime
from typing import Protocol

from .models import RouteSearchResult, SearchRequest


class FlightSourceNotConfigured(RuntimeError):
    """No live flight provider is configured."""


class FlightProviderError(RuntimeError):
    """A configured provider failed to complete a search."""


class FlightProvider(Protocol):
    @property
    def configured(self) -> bool: ...

    async def search(
        self,
        requests: tuple[SearchRequest, ...],
        *,
        manual: bool,
        now: datetime,
    ) -> tuple[RouteSearchResult, ...]: ...


class UnconfiguredFlightProvider:
    """Default provider used only when no source is configured."""

    @property
    def configured(self) -> bool:
        return False

    async def search(
        self,
        requests: tuple[SearchRequest, ...],
        *,
        manual: bool,
        now: datetime,
    ) -> tuple[RouteSearchResult, ...]:
        raise FlightSourceNotConfigured("No flight source is configured.")
