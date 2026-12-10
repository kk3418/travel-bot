from __future__ import annotations

from typing import Protocol

from .models import FlightOffer, SearchRequest


class FlightSourceNotConfigured(RuntimeError):
    """The source-independent first phase has no live flight provider."""


class FlightProviderError(RuntimeError):
    """A configured provider failed to complete a search."""


class FlightProvider(Protocol):
    @property
    def configured(self) -> bool: ...

    async def search(self, request: SearchRequest) -> tuple[FlightOffer, ...]: ...


class UnconfiguredFlightProvider:
    """Default provider for the partial first phase; never returns sample fares."""

    @property
    def configured(self) -> bool:
        return False

    async def search(self, request: SearchRequest) -> tuple[FlightOffer, ...]:
        raise FlightSourceNotConfigured("No authorized flight source is configured.")
