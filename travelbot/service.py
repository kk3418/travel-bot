from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Callable

from .commands import SlashCommand
from .config import Settings
from .constants import (
    CAROUSEL_MAX_PAGES,
    LINE_MAX_MESSAGE_OBJECTS,
    LINE_MAX_URI_CHARS,
)
from .criteria import (
    SearchValidationError,
    default_criteria,
    normalize_destination,
    recover_effective_criteria,
    repair_user_settings,
    resolve_criteria,
    validate_criteria,
)
from .models import (
    DateSearchResult,
    OutboundMessage,
    SearchCriteria,
    SearchOutcome,
    UserSearchSettings,
)
from .pricing import (
    OVERSIZED_OFFER_WARNING,
    build_offer_bubble,
    build_offer_carousel,
    build_search_plan,
    build_status_bubble,
    carousel_alt_text,
    select_outcome,
)
from .provider import FlightProvider, FlightProviderError, FlightSourceNotConfigured
from .store import NotificationStore
from .line import LineClient, LineApiError, flex_payload_fits

logger = logging.getLogger(__name__)
SOURCE_UNCONFIGURED_MESSAGE = "目前尚未設定可用查價來源，無法查詢機票"
QUERY_IN_PROGRESS_MESSAGE = "查詢中，完成後會再傳送結果。"
NO_PUSH_CONTENT_MESSAGE = "今日無符合條件的推播內容。"
QUOTA_EXHAUSTED_MESSAGE = "查價額度已用盡，請明天再試。"
GLOBAL_ERROR_MESSAGE = "查詢暫時無法完成，請稍後再試。"
FAILURE_ANNOTATION_PREFIX = "⚠️ 部分日期查價失敗"
WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    "可用指令：\n"
    "/查詢 — 立即查詢目前設定\n"
    "/目的地 [3碼IATA] — 查看或設定目的地\n"
    "/天數 [N] — 查看或設定旅遊天數\n"
    "/日期 [開始] [結束] — 查看或設定搜索日期區間\n"
    "/重設 — 清除個人設定，回復預設"
)


@dataclass(frozen=True)
class RunResult:
    status: str
    matches: int = 0


class TravelBotService:
    def __init__(
        self,
        settings: Settings,
        provider: FlightProvider,
        line: LineClient,
        store: NotificationStore,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.line = line
        self.store = store
        self._clock = clock or (lambda: datetime.now(self.settings.timezone))
        self._search_lock = asyncio.Lock()
        self._cache: dict[tuple[object, ...], SearchOutcome] = {}
        self._skip_log_dates: dict[str, date] = {}

    def now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=self.settings.timezone)
        return current.astimezone(self.settings.timezone)

    def get_user_search_settings(self, user_id: str) -> UserSearchSettings:
        return self.store.get_user_search_settings(user_id)

    def _criteria_from_overrides(
        self,
        overrides: UserSearchSettings,
        *,
        today: date,
        user_id: str | None = None,
    ) -> SearchCriteria:
        try:
            return resolve_criteria(self.settings, overrides, today=today)
        except SearchValidationError as error:
            recovered = recover_effective_criteria(
                self.settings, overrides, today=today
            )
            logger.warning(
                "Stored settings for %s conflict with current config (%s); "
                "recovered criteria: destination=%s dates=%s..%s trip_days=%s.",
                _mask_user_id(user_id) if user_id else "daily group",
                error,
                recovered.destination,
                recovered.date_start.isoformat(),
                recovered.date_end.isoformat(),
                recovered.trip_days,
            )
            return recovered

    def effective_criteria(
        self, user_id: str, *, today: date | None = None
    ) -> SearchCriteria:
        local_today = today or self.now().date()
        return self._criteria_from_overrides(
            self.store.get_user_search_settings(user_id),
            today=local_today,
            user_id=user_id,
        )

    def default_criteria_for_day(self, *, today: date | None = None) -> SearchCriteria:
        local_today = today or self.now().date()
        return default_criteria(self.settings, today=local_today)

    async def search(
        self,
        *,
        manual: bool = False,
        criteria: SearchCriteria | None = None,
        criteria_factory: Callable[[date], SearchCriteria] | None = None,
    ) -> SearchOutcome:
        """Search once, reusing the day's cached result for the criteria.

        `manual` is kept for callers to express intent; the daily quota is
        shared by scheduled, manual, and HTTP searches and is claimed only on
        a cache miss. Cache entries are keyed by (local date, full criteria).
        """
        def resolve_for(today: date) -> SearchCriteria:
            if criteria_factory is not None:
                resolved = criteria_factory(today)
            elif criteria is not None:
                resolved = criteria
            else:
                resolved = self.default_criteria_for_day(today=today)
            validate_criteria(resolved)
            return resolved

        current = self.now()
        local_date = current.date()
        effective = resolve_for(local_date)
        cached = self._cached_outcome(local_date, effective)
        if cached is not None:
            return cached

        if not self.provider.configured:
            return SearchOutcome(status="unconfigured")

        plan = build_search_plan(self.settings, effective, today=local_date)
        if not plan.departure_dates:
            return SearchOutcome(status="no_results")

        async with self._search_lock:
            # A long search can cross midnight while this request waits for
            # the lock. Recompute the date, dynamic default criteria, and plan
            # so the cache and quota always belong to the current local day.
            current = self.now()
            local_date = current.date()
            effective = resolve_for(local_date)
            cached = self._cached_outcome(local_date, effective)
            if cached is not None:
                return cached
            plan = build_search_plan(self.settings, effective, today=local_date)
            if not plan.departure_dates:
                return SearchOutcome(status="no_results")
            if not self.provider.configured:
                return SearchOutcome(status="unconfigured")
            if not self.store.claim_search(
                local_date,
                current,
                daily_limit=self.settings.daily_search_limit,
            ):
                return SearchOutcome(status="quota_exhausted")
            try:
                provider_results = await self.provider.search(plan, now=current)
            except FlightSourceNotConfigured:
                return SearchOutcome(status="unconfigured")
            except Exception as error:
                logger.exception("Flight provider search failed.")
                return SearchOutcome(status="error", error_message=str(error))

            by_date = {
                result.departure_date: result
                for result in provider_results
                if result.departure_date in plan.departure_dates
            }
            normalized: list[DateSearchResult] = []
            for departure_date in plan.departure_dates:
                result = by_date.get(departure_date)
                if result is None:
                    result = DateSearchResult(
                        departure_date=departure_date,
                        return_date=plan.return_date(departure_date),
                        status="error",
                        error_message="Provider omitted a requested date.",
                    )
                normalized.append(result)
            outcome = select_outcome(
                tuple(normalized), max_offers=len(plan.departure_dates)
            )
            if outcome.status == "results":
                self._cache[self._cache_key(local_date, effective)] = outcome
            return outcome

    @staticmethod
    def _cache_key(
        local_date: date, criteria: SearchCriteria
    ) -> tuple[object, ...]:
        return (local_date, *criteria.as_key())

    def _cached_outcome(
        self, local_date: date, criteria: SearchCriteria
    ) -> SearchOutcome | None:
        stale = [key for key in self._cache if key[0] != local_date]
        for key in stale:
            del self._cache[key]
        return self._cache.get(self._cache_key(local_date, criteria))

    def _log_skip_once(
        self, key: str, local_date: date, message: str, *args: object
    ) -> None:
        if self._skip_log_dates.get(key) == local_date:
            return
        logger.warning(message, *args)
        self._skip_log_dates[key] = local_date

    def format_push_messages(
        self, outcome: SearchOutcome
    ) -> tuple[OutboundMessage, ...]:
        """One carousel of the cheapest dates, with a trailing failure page."""
        if outcome.status != "results":
            return ()
        messages, dropped = self._compose_messages(outcome)
        if dropped:
            logger.warning(
                "Skipped %s offers that did not fit the LINE message limits.",
                dropped,
            )
        return messages

    def format_outcome_messages(
        self, outcome: SearchOutcome
    ) -> tuple[OutboundMessage, ...]:
        """Immediate-query reply: same content as the daily push, or a status text."""
        if outcome.status == "results":
            messages, dropped = self._compose_messages(outcome)
            if dropped:
                logger.warning(
                    "Skipped %s immediate-query offers that did not fit LINE limits.",
                    dropped,
                )
            if messages:
                return messages
            return (
                OutboundMessage(
                    OVERSIZED_OFFER_WARNING.format(
                        count=dropped or len(outcome.offers)
                    )
                ),
            )
        if outcome.status == "unconfigured":
            return (OutboundMessage(SOURCE_UNCONFIGURED_MESSAGE),)
        if outcome.status == "quota_exhausted":
            return (OutboundMessage(QUOTA_EXHAUSTED_MESSAGE),)
        if outcome.status == "error":
            return (OutboundMessage(GLOBAL_ERROR_MESSAGE),)
        return (OutboundMessage(NO_PUSH_CONTENT_MESSAGE),)

    def _compose_messages(
        self, outcome: SearchOutcome
    ) -> tuple[tuple[OutboundMessage, ...], int]:
        deliverable = [
            offer
            for offer in outcome.offers
            if len(offer.booking_url) <= LINE_MAX_URI_CHARS
        ]
        dropped = len(outcome.offers) - len(deliverable)
        top = tuple(deliverable[:CAROUSEL_MAX_PAGES])
        if not top:
            return (), dropped

        status_bubble: tuple[dict[str, object], ...] = ()
        if outcome.failed_dates:
            status_bubble = (
                build_status_bubble(
                    f"{FAILURE_ANNOTATION_PREFIX}（{len(outcome.failed_dates)} 天）"
                ),
            )
        bubbles = [build_offer_bubble(offer) for offer in top]
        while bubbles and not flex_payload_fits(
            build_offer_carousel(tuple(bubbles) + status_bubble)
        ):
            bubbles.pop()
        if not bubbles:
            return (), dropped + len(top)
        if len(bubbles) < len(top):
            dropped += len(top) - len(bubbles)
            logger.warning(
                "Dropped %s offer(s) to fit the LINE flex limit.",
                len(top) - len(bubbles),
            )
        pages = top[: len(bubbles)]
        return (
            (
                OutboundMessage(
                    text=carousel_alt_text(pages),
                    offer=pages[0],
                    offers=pages,
                    flex=build_offer_carousel(tuple(bubbles) + status_bubble),
                ),
            ),
            dropped,
        )

    async def handle_immediate_query(
        self,
        reply_token: str,
        recipient_id: str,
    ) -> None:
        criteria_factory = lambda today: self.effective_criteria(
            recipient_id, today=today
        )
        current = self.now()
        local_date = current.date()
        criteria = criteria_factory(local_date)
        cached = self._cached_outcome(local_date, criteria)
        if cached is not None:
            await self._reply_outcome(
                reply_token, recipient_id, cached
            )
            return

        if not self.provider.configured:
            await self._reply_outcome(
                reply_token,
                recipient_id,
                SearchOutcome(status="unconfigured"),
            )
            return

        plan = build_search_plan(self.settings, criteria, today=local_date)
        if not plan.departure_dates:
            await self._reply_outcome(
                reply_token,
                recipient_id,
                SearchOutcome(status="no_results"),
            )
            return

        if (
            self.store.search_count(local_date)
            >= self.settings.daily_search_limit
        ):
            await self._reply_outcome(
                reply_token,
                recipient_id,
                SearchOutcome(status="quota_exhausted"),
            )
            return

        # This request needs to scrape Google Flights. Acknowledge with the
        # reply token before starting; the result is delivered by push once
        # the search finishes.
        try:
            await self.line.reply(reply_token, QUERY_IN_PROGRESS_MESSAGE)
        except LineApiError:
            logger.warning(
                "Immediate-query in-progress ACK failed; continuing search "
                "and attempting result delivery."
            )
        outcome = await self.search(
            manual=True, criteria_factory=criteria_factory
        )
        messages = self.format_outcome_messages(outcome)
        await self._push_message_batches(
            recipient_id,
            messages,
            context="immediate query",
        )

    async def _reply_outcome(
        self,
        reply_token: str,
        recipient_id: str,
        outcome: SearchOutcome,
    ) -> None:
        messages = self.format_outcome_messages(outcome)
        first_batch = messages[:LINE_MAX_MESSAGE_OBJECTS]
        try:
            await self.line.reply_messages(reply_token, first_batch)
        except LineApiError:
            logger.exception(
                "Immediate-query first reply batch failed; attempting push delivery."
            )
            await self._push_message_batches(
                recipient_id,
                messages,
                context="immediate query fallback",
            )
            return
        await self._push_message_batches(
            recipient_id,
            messages[LINE_MAX_MESSAGE_OBJECTS:],
            context="immediate query",
        )

    async def handle_search_command(
        self,
        reply_token: str,
        user_id: str,
        command: SlashCommand,
    ) -> None:
        """Handle setting/display slash commands without searching."""
        action = command.action
        try:
            today = self.now().date()
            if action == "reset":
                # Clear first so /重設 also works when a config change made
                # the stored overrides invalid.
                self.store.clear_user_search_settings(user_id)
                criteria = resolve_criteria(
                    self.settings,
                    UserSearchSettings(),
                    today=today,
                )
                message = (
                    "已重設個人設定。\n"
                    f"目的地：{criteria.destination}\n"
                    f"旅遊天數：{criteria.trip_days} 天"
                    f"（{criteria.trip_days} 天 {criteria.trip_days - 1} 夜）\n"
                    f"搜索日期：{criteria.date_start.isoformat()}～"
                    f"{criteria.date_end.isoformat()}"
                    f"（共 {criteria.search_days} 天）"
                )
            else:
                current_settings = self.store.get_user_search_settings(user_id)
                if action == "get_destination":
                    criteria = self.effective_criteria(
                        user_id, today=today
                    )
                    message = (
                        f"目前旅遊目的地：{criteria.destination}"
                        f"（出發地：{criteria.origin}）。"
                    )
                elif action == "set_destination":
                    baseline = repair_user_settings(
                        self.settings, current_settings, today=today
                    )
                    destination = normalize_destination(
                        command.destination or "", origin=self.settings.origin
                    )
                    candidate = replace(
                        baseline, destination=destination
                    )
                    criteria = resolve_criteria(
                        self.settings, candidate, today=today
                    )
                    self.store.save_user_search_settings(
                        user_id, candidate, self.now()
                    )
                    message = (
                        f"已將旅遊目的地設為 {criteria.destination}"
                        f"（{criteria.origin} ⇄ {criteria.destination}）。"
                    )
                elif action == "get_trip_days":
                    criteria = self.effective_criteria(
                        user_id, today=today
                    )
                    message = (
                        f"目前旅遊天數：{criteria.trip_days} 天"
                        f"（{criteria.trip_days} 天 {criteria.trip_days - 1} 夜）。"
                    )
                elif action == "set_trip_days":
                    if command.trip_days is None:
                        raise ValueError("Missing trip_days value.")
                    baseline = repair_user_settings(
                        self.settings, current_settings, today=today
                    )
                    candidate = replace(
                        baseline, trip_days=command.trip_days
                    )
                    criteria = resolve_criteria(
                        self.settings, candidate, today=today
                    )
                    self.store.save_user_search_settings(
                        user_id, candidate, self.now()
                    )
                    message = (
                        f"已將旅遊天數設為 {criteria.trip_days} 天"
                        f"（{criteria.trip_days} 天 {criteria.trip_days - 1} 夜）。"
                    )
                elif action == "get_dates":
                    criteria = self.effective_criteria(
                        user_id, today=today
                    )
                    message = (
                        f"目前搜索日期：{criteria.date_start.isoformat()}～"
                        f"{criteria.date_end.isoformat()}"
                        f"（共 {criteria.search_days} 天）。"
                    )
                elif action == "set_dates":
                    if command.date_start is None or command.date_end is None:
                        raise ValueError("Missing date range values.")
                    baseline = repair_user_settings(
                        self.settings, current_settings, today=today
                    )
                    candidate = replace(
                        baseline,
                        date_start=command.date_start,
                        date_end=command.date_end,
                    )
                    criteria = resolve_criteria(
                        self.settings, candidate, today=today
                    )
                    self.store.save_user_search_settings(
                        user_id, candidate, self.now()
                    )
                    message = (
                        f"已將搜索日期設為 {criteria.date_start.isoformat()}～"
                        f"{criteria.date_end.isoformat()}"
                        f"（共 {criteria.search_days} 天）。"
                    )
                else:
                    raise ValueError(
                        f"Unknown slash command action: {action}"
                    )
        except SearchValidationError as error:
            message = str(error)
        try:
            await self.line.reply(reply_token, message)
        except LineApiError:
            logger.warning("Search command reply failed.", exc_info=True)

    async def handle_follow(self, reply_token: str) -> None:
        message = WELCOME_MESSAGE_TEMPLATE.format(
            origin=self.settings.origin,
            destination=self.settings.destination,
        )
        try:
            await self.line.reply(reply_token, message)
        except LineApiError:
            logger.warning("Follow welcome reply failed.", exc_info=True)

    async def run_daily_search(
        self, now: datetime | None = None, *, scheduled: bool = True
    ) -> RunResult:
        """One round of the daily push.

        The scheduled run and manual pushes share the same daily search
        budget and result cache. A scheduled run claims the day's single slot
        only after recipients and the LINE client are usable.
        """
        current = (now or self.now()).astimezone(self.settings.timezone)
        local_date = current.date()
        label = "scheduled search" if scheduled else "manual push"
        recipients = self.settings.line_allowed_user_ids

        if not recipients:
            self._log_skip_once(
                "no_recipients",
                local_date,
                "%s skipped: no allowlisted LINE recipients.",
                label,
            )
            return RunResult(status="no_recipients")
        if not self.line.configured:
            self._log_skip_once(
                "line_unconfigured",
                local_date,
                "%s skipped: LINE client is not configured.",
                label,
            )
            return RunResult(status="line_unconfigured")
        if scheduled and not self.store.claim_schedule_run(local_date, current):
            return RunResult(status="already_run")

        def finish(status: str, at: datetime) -> None:
            if not scheduled:
                return
            effective_at = at.astimezone(self.settings.timezone)
            finish_date = effective_at.date()
            if finish_date == local_date:
                self.store.finish_schedule_run(local_date, status, effective_at)
                return
            # A long search crossed local midnight. The quota/cache entries
            # belong to the new day, so record the completion for the new day
            # (preventing a duplicate 09:00 push from the same-day cache) and
            # mark the displaced original slot as interrupted.
            self.store.finish_schedule_run(
                local_date, "interrupted", effective_at
            )
            if status != "interrupted" and self.store.claim_schedule_run(
                finish_date, effective_at
            ):
                self.store.finish_schedule_run(
                    finish_date, status, effective_at
                )

        if not self.provider.configured:
            logger.warning("%s skipped: no flight source is configured.", label)
            finish("source_unconfigured", current)
            return RunResult(status="source_unconfigured")

        try:
            groups: dict[
                tuple[str, str, date, date, int],
                tuple[SearchCriteria, UserSearchSettings, list[str]],
            ] = {}
            for recipient in recipients:
                overrides = self.store.get_user_search_settings(recipient)
                criteria = self._criteria_from_overrides(
                    overrides, today=local_date, user_id=recipient
                )
                key = criteria.as_key()
                if key in groups:
                    groups[key][2].append(recipient)
                else:
                    groups[key] = (criteria, overrides, [recipient])
            if len(groups) > 1:
                return await self._run_grouped_daily_search(
                    groups,
                    scheduled=scheduled,
                    label=label,
                    finish=finish,
                )

            _, overrides, members = next(iter(groups.values()))
            outcome = await self.search(
                manual=not scheduled,
                criteria_factory=lambda today, overrides=overrides: (
                    self._criteria_from_overrides(
                        overrides, today=today, user_id=members[0]
                    )
                ),
            )
            if outcome.status == "error":
                finish("provider_error", self.now())
                return RunResult(status="provider_error")
            if outcome.status == "unconfigured":
                finish("source_unconfigured", self.now())
                return RunResult(status="source_unconfigured")
            if outcome.status == "quota_exhausted":
                finish("quota_exhausted", self.now())
                return RunResult(status="quota_exhausted")
            if outcome.status == "no_results":
                finish("no_matches", self.now())
                return RunResult(status="no_matches")

            messages = self.format_push_messages(outcome)
            if not messages:
                logger.error("No matching fare message fits the LINE message limits.")
                finish("message_too_long", self.now())
                return RunResult(status="message_too_long")

            delivered = 0
            failed = 0
            for recipient in members:
                pushed = await self._push_message_batches(
                    recipient,
                    messages,
                    context=f"{label} -> {_mask_user_id(recipient)}",
                )
                if pushed:
                    delivered += 1
                else:
                    failed += 1
            if delivered == 0:
                finish("delivery_error", self.now())
                return RunResult(status="delivery_error")

            status = (
                "notified_partial"
                if outcome.failed_dates or failed
                else "notified"
            )
            finish(status, self.now())
            delivered_count = sum(len(message.offers) for message in messages)
            return RunResult(status=status, matches=delivered_count)
        except asyncio.CancelledError:
            # Graceful shutdown can cancel a scheduled/catch-up search. Record
            # it so the next start can reclaim the day instead of leaving a
            # permanent 'running' row. The store can already be closed in the
            # cron-job shutdown race; do not let that mask the cancellation.
            try:
                finish("interrupted", self.now())
            except Exception:
                logger.exception("Could not record interrupted schedule run.")
            raise
        except (LineApiError, FlightProviderError):
            logger.exception("%s could not complete.", label)
            finish("delivery_error", self.now())
            return RunResult(status="delivery_error")
        except Exception:
            logger.exception("Unexpected %s error.", label)
            finish("failed", self.now())
            return RunResult(status="failed")

    async def _run_grouped_daily_search(
        self,
        groups: dict[
            tuple[str, str, date, date, int],
            tuple[SearchCriteria, UserSearchSettings, list[str]],
        ],
        *,
        scheduled: bool,
        label: str,
        finish: Callable[[str, datetime], None],
    ) -> RunResult:
        delivered_users = 0
        failed_users = 0
        failed_dates_seen = False
        delivered_offers = 0
        failure_kinds: list[str] = []

        for criteria, overrides, members in groups.values():
            group_label = (
                f"{label} {criteria.destination} "
                f"{criteria.date_start.isoformat()}..{criteria.date_end.isoformat()} "
                f"trip_days={criteria.trip_days}"
            )
            try:
                outcome = await self.search(
                    manual=not scheduled,
                    criteria_factory=lambda today, overrides=overrides, members=members: (
                        self._criteria_from_overrides(
                            overrides, today=today, user_id=members[0]
                        )
                    ),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("%s search failed.", group_label)
                failure_kinds.append("failed")
                continue

            if outcome.status == "error":
                failure_kinds.append("provider_error")
                continue
            if outcome.status == "unconfigured":
                failure_kinds.append("source_unconfigured")
                continue
            if outcome.status == "quota_exhausted":
                failure_kinds.append("quota_exhausted")
                continue
            if outcome.status == "no_results":
                failure_kinds.append("no_matches")
                continue

            try:
                messages = self.format_push_messages(outcome)
            except Exception:
                logger.exception("%s formatting failed.", group_label)
                failure_kinds.append("failed")
                continue
            if not messages:
                logger.error(
                    "%s: no matching fare message fits the LINE message limits.",
                    group_label,
                )
                failure_kinds.append("message_too_long")
                continue

            group_delivered = 0
            group_offers = sum(len(message.offers) for message in messages)
            for recipient in members:
                try:
                    pushed = await self._push_message_batches(
                        recipient,
                        messages,
                        context=f"{group_label} -> {_mask_user_id(recipient)}",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "%s push failed unexpectedly.", group_label
                    )
                    pushed = False
                if pushed:
                    group_delivered += 1
                    delivered_users += 1
                else:
                    failed_users += 1
            if group_delivered == 0:
                failure_kinds.append("delivery_error")
            else:
                delivered_offers += group_offers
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
        else:
            status = "delivery_error"
        finish(status, self.now())
        return RunResult(status=status, matches=delivered_offers)

    async def _push_message_batches(
        self,
        recipient_id: str,
        messages: tuple[OutboundMessage, ...],
        context: str,
    ) -> bool:
        batch_count = (
            (len(messages) + LINE_MAX_MESSAGE_OBJECTS - 1) // LINE_MAX_MESSAGE_OBJECTS
        )
        for batch_index, start in enumerate(
            range(0, len(messages), LINE_MAX_MESSAGE_OBJECTS), start=1
        ):
            batch = messages[start : start + LINE_MAX_MESSAGE_OBJECTS]
            try:
                await self.line.push_messages(recipient_id, batch)
            except LineApiError:
                logger.warning(
                    "%s push batch %s/%s failed; stopping remaining batches.",
                    context,
                    batch_index,
                    batch_count,
                    exc_info=True,
                )
                return False
        return True

    async def maybe_run_missed_schedule(self, now: datetime | None = None) -> RunResult:
        current = (now or self.now()).astimezone(self.settings.timezone)
        scheduled_time = self.settings.daily_at
        if current.time().replace(tzinfo=None) < scheduled_time:
            return RunResult(status="not_due")
        return await self.run_daily_search(current)


def _mask_user_id(user_id: str) -> str:
    if len(user_id) <= 6:
        return "***"
    return f"{user_id[:3]}...{user_id[-3:]}"
