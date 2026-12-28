"""The daily-push delivery state machine.

``service.py`` used to inline this whole flow in
``_deliver_claimed_users``: claim validation, grouping the claimed
users by identical criteria, one quota-shared provider search per
group, per-channel message composition, the per-recipient pre-push
re-check, and the ``claimed → pushing → notified/delivery_error``
state writes. This module owns that machine; everything it needs
from the service layer — building criteria from stored overrides,
the daily search (cache reuse, no rate limit), message composition,
the actual push, and bulk finishing of claimed-day states — is
injected via ``DeliveryActions`` so the service keeps its public
surface and callers unchanged.

Failure isolation is the contract: one group's search failure never
aborts the other groups, one recipient's push failure never aborts
its group, and a day that reached a terminal state is never retried
later the same day.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Awaitable, Callable, Sequence

from .bot.base import Recipient
from .bot.message import Message
from .models import SearchCriteria, SearchOutcome, UserSearchSettings
from .store import NotificationStore, mask_user_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunResult:
    status: str
    matches: int = 0


@dataclass(frozen=True)
class DeliveryActions:
    """The service-owned actions the delivery machine is injected with.

    ``build_criteria``/``push_batches``/``finish_states`` take keyword
    arguments (``today``/``user_id``, ``context``, ``status``). The
    store itself is passed through: its daily-push-state reads and
    writes are the machine's own bookkeeping, not a service action.
    """

    provider_configured: Callable[[], bool]
    channel_configured: Callable[[str], bool]
    build_criteria: Callable[..., SearchCriteria]
    search: Callable[
        [Callable[[date], SearchCriteria]], Awaitable[SearchOutcome]
    ]
    format_push_messages: Callable[
        [str, SearchOutcome], tuple[Message, ...]
    ]
    push_batches: Callable[..., Awaitable[bool]]
    finish_states: Callable[[Sequence[str], date, str], None]
    now: Callable[[], datetime]
    store: NotificationStore


async def deliver_claimed_users(
    actions: DeliveryActions,
    claimed: tuple[str, ...],
    *,
    local_date: date,
    hhmm: str,
    current: datetime,
) -> RunResult:
    if not claimed:
        return RunResult(status="no_due_users")
    if not actions.provider_configured():
        actions.finish_states(claimed, local_date, "source_unconfigured")
        return RunResult(status="source_unconfigured")

    registered = set(actions.store.list_recipients())
    groups: dict[
        tuple[object, ...],
        tuple[SearchCriteria, UserSearchSettings, list[Recipient]],
    ] = {}
    for key in claimed:
        recipient = _recipient_from_key(key)
        setting = actions.store.get_notify_setting(key)
        if (
            recipient is None
            or not actions.channel_configured(recipient.channel)
            or not setting.enabled
            or setting.daily_time != hhmm
            or setting.start_date is None
            or setting.start_date > local_date
            or (recipient.channel, recipient.user_id) not in registered
        ):
            actions.store.delete_daily_push_state_if_claimed(
                key, local_date
            )
            continue
        overrides = actions.store.get_user_search_settings(key)
        criteria = actions.build_criteria(
            overrides, today=local_date, user_id=key
        )
        normalized = actions.store.get_user_search_settings(key)
        group_key = criteria.as_key()
        if group_key in groups:
            groups[group_key][2].append(recipient)
        else:
            groups[group_key] = (criteria, normalized, [recipient])
    if not groups:
        return RunResult(status="no_due_users")

    delivered_users = 0
    failed_users = 0
    delivered_offers = 0
    failed_dates_seen = False
    failure_kinds: list[str] = []

    for criteria, overrides, members in groups.values():
        max_stops_label = (
            "unlimited"
            if criteria.max_stops is None
            else str(criteria.max_stops)
        )
        group_label = (
            f"daily push {criteria.destination} "
            f"{criteria.date_start.isoformat()}..{criteria.date_end.isoformat()} "
            f"airlines={','.join(criteria.airlines)} "
            f"max_stops={max_stops_label} source={criteria.source}"
        )
        try:
            outcome = await actions.search(
                lambda today, overrides=overrides, members=members: (
                    actions.build_criteria(
                        overrides, today=today, user_id=members[0].key
                    )
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s search failed.", group_label)
            actions.finish_states(
                [recipient.key for recipient in members],
                local_date,
                "failed",
            )
            failure_kinds.append("failed")
            continue

        if outcome.status in {
            "error",
            "unconfigured",
            "quota_exhausted",
            "no_results",
        }:
            status_map = {
                "error": "provider_error",
                "unconfigured": "source_unconfigured",
                "quota_exhausted": "quota_exhausted",
                "no_results": "no_matches",
            }
            kind = status_map[outcome.status]
            failure_kinds.append(kind)
            actions.finish_states(
                [recipient.key for recipient in members],
                local_date,
                kind,
            )
            continue

        group_delivered = 0
        group_delivered_offers: dict[str, int] = {}
        any_messages = False
        composed_cache: dict[
            tuple[str, int], tuple[Message, ...] | str
        ] = {}

        def compose_for(
            channel: str, limit: int
        ) -> tuple[Message, ...] | str:
            nonlocal any_messages
            cache_key = (channel, limit)
            if cache_key not in composed_cache:
                try:
                    messages = actions.format_push_messages(
                        channel, _limit_outcome(outcome, limit)
                    )
                except Exception:
                    logger.exception(
                        "%s formatting failed for %s (result_limit=%s).",
                        group_label,
                        channel,
                        limit,
                    )
                    composed_cache[cache_key] = "failed"
                else:
                    if not messages:
                        logger.error(
                            "%s: no matching fare message fits the %s "
                            "message limits (result_limit=%s).",
                            group_label,
                            channel,
                            limit,
                        )
                        composed_cache[cache_key] = "message_too_long"
                    else:
                        composed_cache[cache_key] = messages
                        any_messages = True
            return composed_cache[cache_key]

        for channel, channel_members in _group_by_channel(members).items():
            for recipient in channel_members:
                setting = actions.store.get_notify_setting(recipient.key)
                # Compose before the pre-push re-check to preserve the
                # existing group-level failure/partial status semantics when
                # every recipient in a group became ineligible mid-search.
                composed = compose_for(channel, setting.result_limit)
                if isinstance(composed, str):
                    if composed not in failure_kinds:
                        failure_kinds.append(composed)
                    actions.finish_states([recipient.key], local_date, composed)
                    continue
                messages = composed
                # Pre-push re-check: unfollow/reset/disable/time/limit
                # changes may happen while the provider search is in flight.
                state = actions.store.get_daily_push_state(
                    recipient.key, local_date
                )
                current_registered = actions.store.is_recipient_registered(
                    recipient.channel, recipient.user_id
                )
                if not (
                    setting.enabled
                    and actions.channel_configured(recipient.channel)
                    and setting.daily_time == hhmm
                    and setting.start_date is not None
                    and setting.start_date <= local_date
                    and current_registered
                    and state == "claimed"
                ):
                    actions.store.delete_daily_push_state_if_claimed(
                        recipient.key, local_date
                    )
                    continue
                push_now = actions.now()
                if not actions.store.update_daily_push_state(
                    recipient.key, local_date, "pushing", push_now
                ):
                    continue
                try:
                    pushed = await actions.push_batches(
                        recipient,
                        messages,
                        context=(
                            f"{group_label} -> "
                            f"{mask_user_id(recipient.key)}"
                        ),
                    )
                except asyncio.CancelledError:
                    # State stays "pushing" so an uncertain in-flight
                    # delivery is not repeated later the same day.
                    raise
                except Exception:
                    logger.exception(
                        "%s push failed unexpectedly.", group_label
                    )
                    pushed = False
                finish_now = actions.now()
                if pushed:
                    group_delivered += 1
                    delivered_users += 1
                    group_delivered_offers[channel] = max(
                        group_delivered_offers.get(channel, 0),
                        sum(len(message.offers) for message in messages),
                    )
                    updated = actions.store.update_daily_push_state(
                        recipient.key,
                        local_date,
                        "notified",
                        finish_now,
                    )
                    if updated:
                        finish_date = finish_now.date()
                        if finish_date != local_date:
                            # A 23:59 push completing after midnight
                            # counts as the new local day's one push too.
                            actions.store.record_daily_push_state(
                                recipient.key,
                                finish_date,
                                "notified",
                                finish_now,
                            )
                else:
                    failed_users += 1
                    actions.store.update_daily_push_state(
                        recipient.key,
                        local_date,
                        "delivery_error",
                        finish_now,
                    )
        if group_delivered == 0 and any_messages:
            failure_kinds.append("delivery_error")
        elif group_delivered > 0:
            delivered_offers += sum(group_delivered_offers.values())
            if outcome.failed_dates:
                failed_dates_seen = True

    if delivered_users > 0:
        status = (
            "notified_partial"
            if failed_users or failure_kinds or failed_dates_seen
            else "notified"
        )
    elif failure_kinds and all(
        kind == "quota_exhausted" for kind in failure_kinds
    ):
        status = "quota_exhausted"
    elif failure_kinds and all(
        kind == "no_matches" for kind in failure_kinds
    ):
        status = "no_matches"
    elif failure_kinds and all(
        kind == "provider_error" for kind in failure_kinds
    ):
        status = "provider_error"
    elif failure_kinds and all(
        kind == "source_unconfigured" for kind in failure_kinds
    ):
        status = "source_unconfigured"
    elif failure_kinds and all(
        kind == "message_too_long" for kind in failure_kinds
    ):
        status = "message_too_long"
    else:
        status = "delivery_error"
    return RunResult(status=status, matches=delivered_offers)


def _limit_outcome(outcome: SearchOutcome, limit: int) -> SearchOutcome:
    if len(outcome.offers) <= limit:
        return outcome
    return SearchOutcome(
        status=outcome.status,
        offers=outcome.offers[:limit],
        failed_dates=outcome.failed_dates,
        error_message=outcome.error_message,
    )


def _recipient_from_key(key: str) -> Recipient | None:
    channel, separator, user_id = key.partition(":")
    if not separator or not channel or not user_id:
        return None
    return Recipient(channel, user_id)


def _group_by_channel(
    recipients: list[Recipient],
) -> dict[str, list[Recipient]]:
    """Group recipients by channel so each channel composes/pushes its own."""
    by_channel: dict[str, list[Recipient]] = {}
    for recipient in recipients:
        by_channel.setdefault(recipient.channel, []).append(recipient)
    return by_channel
