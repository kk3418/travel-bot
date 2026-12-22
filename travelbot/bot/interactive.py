"""The channel-neutral interactive setting state machine.

``service.py`` used to carry two ~80% line-identical copies of the
pending ("待填") setting flow — one for Telegram, one for LINE — split
across ``_PendingTelegramSetting``/``_PendingLineSetting`` and the
paired ``_start_*_setting_prompt``/``_handle_pending_*_setting``
methods. This module merges them into one machine keyed by what the
user is being asked for; everything that genuinely differs per platform
(how a status prompt is delivered, the enforced date boundaries, and
the keyboard/picker payload attached to each prompt) is injected via
``ChannelBinding``.

Pending entries live in a caller-owned dict, so the service keeps its
existing per-channel dicts and their access pattern unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Awaitable, Callable, Protocol, runtime_checkable

from ..criteria import (
    SearchValidationError,
    normalize_airline_code,
    normalize_airlines,
    normalize_destination,
    parse_date_value,
    repair_user_settings,
    resolve_criteria,
)
from ..models import SearchCriteria
from .base import Recipient, ReplyTarget
from .texts import (
    AIRLINES_ADD_PROMPT,
    DATES_END_PROMPT_TEMPLATE,
    DATES_START_PROMPT_TEMPLATE,
    DESTINATION_PROMPT_TEMPLATE,
)

if TYPE_CHECKING:
    from ..config import Settings
    from ..store import NotificationStore

# Opaque per-channel attachment for a status prompt: a Telegram
# reply_markup dict or a LINE date-picker action (None for plain text).
# The flow never inspects it; the injected send_status hook knows how
# to attach it to the channel's message shape.
PromptPayload = object


@runtime_checkable
class AirlinesMenuSender(Protocol):
    """The channel's airlines-menu delivery hook (service injects it)."""

    async def __call__(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        criteria: SearchCriteria,
        *,
        prefix: str = "",
    ) -> bool: ...


@dataclass(frozen=True)
class PendingSetting:
    """One user's in-flight interactive setting.

    Merged channel-neutral replacement for service's former
    ``_PendingTelegramSetting``/``_PendingLineSetting``, whose fields
    were identical.
    """

    action: str
    date_start: date | None = None


@dataclass(frozen=True)
class DateBoundaries:
    """Platform date bounds enforced on interactive date replies.

    All-``None`` (Telegram free-text replies) disables the range check;
    LINE pins its date-picker range so text and postback agree.
    """

    min_date: date | None = None
    max_start_date: date | None = None
    max_end_date: date | None = None

    def check_start(self, start: date) -> None:
        if (self.min_date is not None and start < self.min_date) or (
            self.max_start_date is not None and start > self.max_start_date
        ):
            raise SearchValidationError("日期超出可選範圍。", field="date_start")

    def check_end(self, end: date) -> None:
        if (self.min_date is not None and end < self.min_date) or (
            self.max_end_date is not None and end > self.max_end_date
        ):
            raise SearchValidationError("日期超出可選範圍。", field="date_end")


@dataclass(frozen=True)
class ChannelBinding:
    """The per-channel differences injected into the shared flow.

    Payload fields/hooks return the opaque ``PromptPayload`` attachment
    for a prompt. ``terminal_dates_payload`` is attached when a dates
    flow replies terminally (completed, or aborted by a validation
    error): Telegram removes the keyboard there, LINE sends plain text.
    ``send_status``/``send_airlines_menu`` deliver through the channel's
    reply pipeline and report delivery as a bool, enabling the shared
    set-pending-then-roll-back-on-failure dance.
    """

    label: str
    boundaries: DateBoundaries
    destination_prompt_payload: PromptPayload
    dates_start_prompt_payload: Callable[[date], PromptPayload]
    airline_add_prompt_payload: PromptPayload
    dates_end_prompt_payload: Callable[[date], PromptPayload]
    terminal_dates_payload: PromptPayload
    send_status: Callable[
        [ReplyTarget, str, PromptPayload], Awaitable[bool]
    ]
    send_airlines_menu: AirlinesMenuSender


class InteractiveSettingFlow:
    """The shared pending-setting state machine for one channel."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: NotificationStore,
        now: Callable[[], datetime],
        effective_criteria: Callable[[Recipient, date], SearchCriteria],
        pending: dict[str, PendingSetting],
        binding: ChannelBinding,
    ) -> None:
        self._settings = settings
        self._store = store
        self._now = now
        self._effective_criteria = effective_criteria
        self._pending = pending
        self._binding = binding

    async def start_prompt(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        action: str,
    ) -> None:
        """Ask for a destination or the departure date (sets pending)."""
        key = recipient.key
        today = self._now().date()
        criteria = self._effective_criteria(recipient, today)
        if action == "get_destination":
            pending = PendingSetting("destination")
            message = DESTINATION_PROMPT_TEMPLATE.format(
                destination=criteria.destination,
                origin=criteria.origin,
            )
            payload: PromptPayload = self._binding.destination_prompt_payload
        elif action == "get_dates":
            pending = PendingSetting("dates_start")
            message = DATES_START_PROMPT_TEMPLATE.format(
                date_start=criteria.date_start.isoformat(),
                date_end=criteria.date_end.isoformat(),
            )
            payload = self._binding.dates_start_prompt_payload(today)
        else:
            raise ValueError(
                f"Unknown {self._binding.label} setting action: {action}"
            )
        # Set pending before awaiting so a concurrent reply in the same batch
        # sees it; if the prompt itself fails to send, drop it again.
        self._pending[key] = pending
        delivered = await self._binding.send_status(target, message, payload)
        if not delivered and self._pending.get(key) is pending:
            self._pending.pop(key, None)

    async def start_airline_add_prompt(
        self,
        target: ReplyTarget,
        recipient: Recipient,
    ) -> None:
        """Ask for an airline code to add (sets pending)."""
        key = recipient.key
        pending = PendingSetting("airline_add")
        self._pending[key] = pending
        delivered = await self._binding.send_status(
            target,
            AIRLINES_ADD_PROMPT,
            self._binding.airline_add_prompt_payload,
        )
        if not delivered and self._pending.get(key) is pending:
            self._pending.pop(key, None)

    async def handle_pending(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        pending: PendingSetting,
        *,
        text: str | None = None,
        postback_date: date | None = None,
    ) -> None:
        """Apply the user's reply (text and/or postback date) to a pending."""
        key = recipient.key
        today = self._now().date()
        payload: PromptPayload = None
        try:
            if pending.action == "destination":
                self._pending.pop(key, None)
                current_settings = self._store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self._settings, current_settings, today=today
                )
                destination = normalize_destination(
                    text or "", origin=self._settings.origin
                )
                candidate = replace(baseline, destination=destination)
                criteria = resolve_criteria(
                    self._settings, candidate, today=today
                )
                self._store.save_user_search_settings(
                    key, candidate, self._now()
                )
                message = (
                    f"已將旅遊目的地設為 {criteria.destination}"
                    f"（{criteria.origin} ⇄ {criteria.destination}）。"
                )
            elif pending.action == "airline_add":
                self._pending.pop(key, None)
                current_settings = self._store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self._settings, current_settings, today=today
                )
                code = normalize_airline_code(text or "")
                current_criteria = self._effective_criteria(
                    recipient, today
                )
                if code in current_criteria.airlines:
                    await self._binding.send_airlines_menu(
                        target,
                        recipient,
                        current_criteria,
                        prefix=f"航空公司 {code} 已在清單中。\n",
                    )
                    return
                candidate = replace(
                    baseline,
                    airlines=normalize_airlines(
                        (*current_criteria.airlines, code)
                    ),
                )
                criteria = resolve_criteria(
                    self._settings, candidate, today=today
                )
                self._store.save_user_search_settings(
                    key, candidate, self._now()
                )
                await self._binding.send_airlines_menu(
                    target,
                    recipient,
                    criteria,
                    prefix=f"已新增航空公司 {code}。\n",
                )
                return
            elif pending.action == "dates_start":
                start = (
                    postback_date
                    if postback_date is not None
                    else parse_date_value(text or "", field="date_start")
                )
                self._binding.boundaries.check_start(start)
                if start < today:
                    raise SearchValidationError(
                        "出發日不得早於今天。", field="date_start"
                    )
                next_pending = PendingSetting("dates_end", date_start=start)
                self._pending[key] = next_pending
                message = DATES_END_PROMPT_TEMPLATE.format(
                    date_start=start.isoformat(),
                )
                payload = self._binding.dates_end_prompt_payload(start)
                delivered = await self._binding.send_status(
                    target, message, payload
                )
                if (
                    not delivered
                    and self._pending.get(key) is next_pending
                ):
                    self._pending.pop(key, None)
                return
            elif pending.action == "dates_end":
                self._pending.pop(key, None)
                end = (
                    postback_date
                    if postback_date is not None
                    else parse_date_value(text or "", field="date_end")
                )
                self._binding.boundaries.check_end(end)
                if pending.date_start is None:
                    raise ValueError("Missing start date for pending dates.")
                current_settings = self._store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self._settings, current_settings, today=today
                )
                candidate = replace(
                    baseline,
                    date_start=pending.date_start,
                    date_end=end,
                )
                criteria = resolve_criteria(
                    self._settings, candidate, today=today
                )
                self._store.save_user_search_settings(
                    key, candidate, self._now()
                )
                message = (
                    f"已將出發日期設為 {criteria.date_start.isoformat()}、"
                    f"回程日期設為 {criteria.date_end.isoformat()}。"
                )
                payload = self._binding.terminal_dates_payload
            else:
                raise ValueError(
                    f"Unknown pending {self._binding.label} setting: "
                    f"{pending.action}"
                )
        except SearchValidationError as error:
            self._pending.pop(key, None)
            if pending.action in ("dates_start", "dates_end"):
                payload = self._binding.terminal_dates_payload
            message = str(error)
        await self._binding.send_status(target, message, payload)
