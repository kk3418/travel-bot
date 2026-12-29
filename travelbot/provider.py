from __future__ import annotations

from collections.abc import Mapping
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


class RoutingFlightProvider:
    """Route each search to the provider selected by ``criteria.source``."""

    def __init__(self, providers: Mapping[str, FlightProvider]) -> None:
        self._providers = dict(providers)

    @property
    def configured(self) -> bool:
        return any(provider.configured for provider in self._providers.values())

    def provider_for(self, source: str) -> FlightProvider | None:
        return self._providers.get(source)

    async def search(
        self,
        criteria: SearchCriteria,
        *,
        now: datetime,
        max_stops: int | None = None,
    ) -> tuple[DateSearchResult, ...]:
        provider = self._providers.get(criteria.source)
        if provider is None:
            raise FlightSourceNotConfigured(
                f"Flight source is not configured: {criteria.source}."
            )
        if not provider.configured:
            raise FlightSourceNotConfigured(
                f"Flight source is not configured: {criteria.source}."
            )
        return await provider.search(
            criteria, now=now, max_stops=max_stops
        )

    async def close(self) -> None:
        for provider in self._providers.values():
            close = getattr(provider, "close", None)
            if close is None:
                continue
            try:
                await close()
            except Exception:
                pass
