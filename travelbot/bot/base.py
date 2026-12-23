from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Mapping, Protocol

from ..models import SearchOutcome
from .message import Message

LINE_CHANNEL = "line"
TELEGRAM_CHANNEL = "telegram"


class TransportError(RuntimeError):
    """A neutral transport failure.

    Channel-specific error detail (LINE's reply-token expiry, Telegram's
    message-id, HTTP statuses) stays inside the adapter; the pipeline only
    catches this base type.
    """


@dataclass(frozen=True)
class Recipient:
    """A user identity scoped to one channel (LINE userId / Telegram chat id).

    The ``key`` property is the channel-qualified string used as the storage
    key for per-user settings, so a LINE user and a Telegram chat that happen
    to share a raw id never collide.
    """

    channel: str
    user_id: str

    @property
    def key(self) -> str:
        return f"{self.channel}:{self.user_id}"


def channel_key(channel: str, user_id: str) -> str:
    """Channel-qualified storage key for a bare (channel, user_id) pair."""
    return f"{channel}:{user_id}"


@dataclass(frozen=True)
class ReplyTarget:
    """Opaque handle for replying to the message that triggered an event.

    ``channel`` routes the reply to the right adapter; ``key`` is the
    channel-specific reply identifier (a LINE reply token, a Telegram chat
    id). LINE replies also carry the inbound ``user_id`` so the LINE adapter
    can mint a per-recipient settings-page token; Telegram ignores it. The
    pipeline treats ``key`` as an opaque capability and never inspects it.
    """

    key: str
    channel: str = LINE_CHANNEL
    user_id: str = ""


@dataclass(frozen=True)
class InboundEvent:
    """A channel-neutral inbound event, normalized from a raw payload.

    LINE webhook events and Telegram updates both normalize to this shape
    before entering shared command handling.
    """

    recipient: Recipient
    target: ReplyTarget | None
    kind: str  # "message" | "welcome" | "postback" | "unfollow" | "callback"
    text: str = ""
    postback_data: str = ""
    postback_date: date | None = None
    callback_query_id: str = ""
    callback_message_id: int | None = None
    callback_data: str = ""


class ChatTransport(Protocol):
    """The channel-neutral transport port implemented by each adapter.

    ``reply`` attaches to the source message of an inbound event; ``push``
    sends proactively to a user (a bare channel-scoped id). ``compose`` turns
    a search outcome into neutral messages applying the channel's own limits.
    """

    @property
    def configured(self) -> bool: ...

    def compose(self, outcome: SearchOutcome) -> tuple[Message, ...]: ...

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None: ...

    async def push(self, user: str, messages: tuple[Message, ...]) -> None: ...


class TransportRouter:
    """Routes reply/push/compose to the per-channel adapter.

    The service depends on this facade instead of a concrete channel, so
    adding a channel later means adding one adapter plus one registry entry.
    """

    def __init__(self, transports: Mapping[str, ChatTransport]) -> None:
        self._transports = dict(transports)

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self._transports)

    def __contains__(self, channel: str) -> bool:
        return channel in self._transports

    def __getitem__(self, channel: str) -> ChatTransport:
        return self._transports[channel]

    def configured(self, channel: str) -> bool:
        transport = self._transports.get(channel)
        return transport is not None and transport.configured

    def compose(self, channel: str, outcome: SearchOutcome) -> tuple[Message, ...]:
        return self._transports[channel].compose(outcome)

    async def reply(self, target: ReplyTarget, messages: tuple[Message, ...]) -> None:
        await self._transports[target.channel].reply(target, messages)

    async def push(self, recipient: Recipient, messages: tuple[Message, ...]) -> None:
        await self._transports[recipient.channel].push(recipient.user_id, messages)

    async def close(self) -> None:
        for transport in self._transports.values():
            close = getattr(transport, "close", None)
            if close is not None:
                await close()
