from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..models import SearchOutcome
from .message import Message


class TransportError(RuntimeError):
    """A neutral transport failure.

    Channel-specific error detail (LINE's reply-token expiry, Telegram's
    message-id, HTTP statuses) stays inside the adapter; the pipeline only
    catches this base type.
    """


@dataclass(frozen=True)
class ReplyTarget:
    """Opaque handle for replying to the message that triggered an event.

    For LINE this wraps a reply token; other channels use their own
    identifier. The pipeline treats it as an opaque capability and never
    inspects ``key``.
    """

    key: str


class ChatTransport(Protocol):
    """The channel-neutral transport port used by the pipeline.

    ``reply`` attaches to the source message of an inbound event; ``push``
    sends proactively to a user. ``compose`` turns a search outcome into
    neutral messages applying the channel's own limits (so the pipeline never
    produces content the channel would reject).
    """

    @property
    def configured(self) -> bool: ...

    def compose(self, outcome: SearchOutcome) -> tuple[Message, ...]: ...

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None: ...

    async def push(self, user: str, messages: tuple[Message, ...]) -> None: ...
