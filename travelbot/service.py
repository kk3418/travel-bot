from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from .commands import IMMEDIATE_QUERY_COMMAND
from .config import Settings
from .constants import (
    CAROUSEL_MAX_PAGES,
    LINE_MAX_MESSAGE_OBJECTS,
    LINE_MAX_URI_CHARS,
)
from .models import DateSearchResult, OutboundMessage, SearchOutcome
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
REPLY_TIMEOUT_SECONDS = 40
FAILURE_ANNOTATION_PREFIX = "⚠️ 部分日期查價失敗"
WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    "傳送「" + IMMEDIATE_QUERY_COMMAND + "」或點下方按鈕，即可查詢。"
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
        self._cache: tuple[date, SearchOutcome] | None = None
        self._skip_log_dates: dict[str, date] = {}

    def now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=self.settings.timezone)
        return current.astimezone(self.settings.timezone)

    async def search(self, *, manual: bool = False) -> SearchOutcome:
        """Search once, reusing the day's cached result when available.

        `manual` is kept for callers to express intent; the daily quota is
        shared by scheduled and manual searches and is claimed only on a
        cache miss.
        """
        current = self.now()
        local_date = current.date()
        cached = self._cached_outcome(local_date)
        if cached is not None:
            return cached

        if not self.provider.configured:
            return SearchOutcome(status="unconfigured")

        plan = build_search_plan(self.settings, today=local_date)
        if not plan.departure_dates:
            return SearchOutcome(status="no_results")

        async with self._search_lock:
            # A long search can cross midnight while this request waits for
            # the lock. Recompute the date and plan so the cache and quota
            # always belong to the current local day.
            current = self.now()
            local_date = current.date()
            cached = self._cached_outcome(local_date)
            if cached is not None:
                return cached
            plan = build_search_plan(self.settings, today=local_date)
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
                self._cache = (local_date, outcome)
            return outcome

    def _cached_outcome(self, local_date: date) -> SearchOutcome | None:
        if self._cache is None:
            return None
        cached_date, outcome = self._cache
        if cached_date != local_date:
            self._cache = None
            return None
        return outcome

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
        search_task = asyncio.create_task(self.search(manual=True))
        try:
            outcome = await asyncio.wait_for(
                asyncio.shield(search_task), timeout=REPLY_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            # Reply tokens are short-lived and a 15-date search often exceeds
            # 40 seconds. Use a push for the ACK; if that fails, keep the
            # search running and still try to deliver the result.
            try:
                await self.line.push(recipient_id, QUERY_IN_PROGRESS_MESSAGE)
            except LineApiError:
                logger.warning(
                    "Immediate-query ACK push failed; continuing search and "
                    "attempting result delivery."
                )
            outcome = await search_task
            slow_messages = self.format_outcome_messages(outcome)
            await self._push_message_batches(
                recipient_id,
                slow_messages,
                context="immediate query",
            )
        else:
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
            if scheduled:
                self.store.finish_schedule_run(local_date, status, at)

        if not self.provider.configured:
            logger.warning("%s skipped: no flight source is configured.", label)
            finish("source_unconfigured", current)
            return RunResult(status="source_unconfigured")

        try:
            outcome = await self.search(manual=not scheduled)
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
            for recipient in recipients:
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
