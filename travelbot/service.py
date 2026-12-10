from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .config import Settings
from .constants import LINE_MAX_MESSAGE_OBJECTS
from .models import OutboundMessage, PricedOffer, RouteSearchResult, SearchOutcome
from .pricing import (
    OVERSIZED_OFFER_WARNING,
    build_offer_batch,
    build_search_requests,
    filter_offers,
    offer_identity,
)
from .provider import FlightProvider, FlightProviderError, FlightSourceNotConfigured
from .store import NotificationStore
from .line import LineClient, LineApiError

logger = logging.getLogger(__name__)
SOURCE_UNCONFIGURED_MESSAGE = "目前尚未設定可用查價來源，無法查詢機票"
QUERY_IN_PROGRESS_MESSAGE = "查詢中，完成後會再傳送結果。"
REPLY_TIMEOUT_SECONDS = 40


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
        self._monitors = {monitor.id: monitor for monitor in settings.monitors}

    def now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=self.settings.timezone)
        return current.astimezone(self.settings.timezone)

    async def search(
        self, trip_days_override: int | None = None, *, manual: bool = False
    ) -> SearchOutcome:
        if not self.provider.configured:
            return SearchOutcome(status="unconfigured")
        requests = build_search_requests(
            self.settings,
            trip_days_override=trip_days_override,
            today=self.now().date(),
        )
        if not requests:
            return SearchOutcome(status="no_results")

        try:
            provider_results = await self.provider.search(
                requests, manual=manual, now=self.now()
            )
        except FlightSourceNotConfigured:
            return SearchOutcome(status="unconfigured")
        except Exception as error:
            logger.exception("Flight provider search failed.")
            return SearchOutcome(status="error", error_message=str(error))

        by_key = {
            (result.monitor_id, result.origin, result.destination): result
            for result in provider_results
        }
        matched: list[PricedOffer] = []
        route_results: list[RouteSearchResult] = []
        for request in requests:
            monitor = self._monitors[request.monitor_id]
            for origin in request.origins:
                for destination in request.destinations:
                    key = (request.monitor_id, origin, destination)
                    result = by_key.get(key)
                    if result is None:
                        result = RouteSearchResult(
                            monitor_id=request.monitor_id,
                            origin=origin,
                            destination=destination,
                            status="error",
                            error_message="Provider omitted a requested route.",
                        )
                    route_results.append(result)
                    if result.status != "ok":
                        continue
                    try:
                        matched.extend(
                            filter_offers(
                                result.offers,
                                request,
                                monitor,
                                self.settings,
                                today=self.now().date(),
                            )
                        )
                    except Exception as error:
                        logger.warning(
                            "Offer filtering failed for %s-%s: %s",
                            origin,
                            destination,
                            error,
                        )
                        route_results[-1] = RouteSearchResult(
                            monitor_id=request.monitor_id,
                            origin=origin,
                            destination=destination,
                            status="error",
                            error_message=f"Offer filtering failed: {error}",
                        )

        status = "unconfigured"
        if matched:
            status = "results"
        elif any(
            result.status in {"error", "quota_exhausted"} for result in route_results
        ):
            status = "error"
        elif any(result.status == "ok" for result in route_results):
            status = "no_results"
        return SearchOutcome(
            status=status,  # type: ignore[arg-type]
            offers=tuple(sorted(matched, key=lambda item: item.reference_total_twd)),
            route_results=tuple(route_results),
        )

    @staticmethod
    def format_outcome_messages(outcome: SearchOutcome) -> tuple[OutboundMessage, ...]:
        messages: list[OutboundMessage] = []
        if outcome.offers:
            batch = build_offer_batch(outcome.offers)
            messages.extend(batch.messages)
            if batch.oversized_offers:
                logger.warning(
                    "Skipped %s immediate-query offers whose complete LINE message exceeds the text limit.",
                    len(batch.oversized_offers),
                )
                messages.append(
                    OutboundMessage(
                        OVERSIZED_OFFER_WARNING.format(count=len(batch.oversized_offers))
                    )
                )
        elif outcome.status == "no_results":
            messages.append(OutboundMessage("查無符合條件的機票"))
        elif not outcome.route_results:
            if outcome.status == "unconfigured":
                messages.append(OutboundMessage(SOURCE_UNCONFIGURED_MESSAGE))
            elif outcome.status == "error":
                messages.append(OutboundMessage("查詢暫時無法完成，請稍後再試。"))

        for result in outcome.route_results:
            if result.status == "ok":
                continue
            route = f"{result.origin.upper()} ⇄ {result.destination.upper()}"
            if result.status == "unsupported":
                text = f"{route}：尚無可用查價來源（航線未營運或未涵蓋）。"
            elif result.status == "quota_exhausted":
                text = f"{route}：查價額度已用盡，本次尚未完成查詢。"
            else:
                text = f"{route}：來源錯誤，暫時無法完成查價。"
            messages.append(OutboundMessage(text))

        if not messages:
            return (OutboundMessage("無法完整顯示查詢結果，請稍後再試。"),)
        return tuple(messages)

    async def handle_immediate_query(
        self,
        reply_token: str,
        recipient_id: str,
        trip_days: int,
    ) -> None:
        search_task = asyncio.create_task(self.search(trip_days, manual=True))
        try:
            outcome = await asyncio.wait_for(
                asyncio.shield(search_task), timeout=REPLY_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            try:
                await self.line.reply(reply_token, QUERY_IN_PROGRESS_MESSAGE)
            except LineApiError:
                logger.exception("Immediate-query ACK reply failed; stopping delivery.")
                search_task.cancel()
                await asyncio.gather(search_task, return_exceptions=True)
                return
            outcome = await search_task
            await self._push_message_batches(
                recipient_id,
                self.format_outcome_messages(outcome),
                context="immediate query",
            )
        else:
            messages = self.format_outcome_messages(outcome)
            first_batch = messages[:LINE_MAX_MESSAGE_OBJECTS]
            try:
                await self.line.reply_messages(
                    reply_token, tuple(message.text for message in first_batch)
                )
            except LineApiError:
                logger.exception("Immediate-query first reply batch failed; stopping delivery.")
                return
            self._record_delivered_messages(first_batch, self.now())
            await self._push_message_batches(
                recipient_id,
                messages[LINE_MAX_MESSAGE_OBJECTS:],
                context="immediate query",
            )

    async def run_daily_search(self, now: datetime | None = None) -> RunResult:
        current = (now or self.now()).astimezone(self.settings.timezone)
        local_date = current.date()
        if not self.store.claim_schedule_run(local_date, current):
            return RunResult(status="already_run")

        if not self.provider.configured:
            logger.warning("Scheduled search skipped: no flight source is configured.")
            self.store.finish_schedule_run(local_date, "source_unconfigured", current)
            return RunResult(status="source_unconfigured")
        if not self.settings.line_user_id or not self.line.configured:
            logger.warning("Scheduled search skipped: LINE push recipient/client is not configured.")
            self.store.finish_schedule_run(local_date, "line_unconfigured", current)
            return RunResult(status="line_unconfigured")

        try:
            outcome = await self.search()
            self.store.record_schedule_route_statuses(
                local_date, outcome.route_results, self.now()
            )
            has_source_error = any(
                result.status in {"error", "quota_exhausted"}
                for result in outcome.route_results
            )
            if outcome.status == "error":
                status = (
                    "quota_exhausted"
                    if any(
                        result.status == "quota_exhausted"
                        for result in outcome.route_results
                    )
                    and not any(
                        result.status == "error" for result in outcome.route_results
                    )
                    else "provider_error"
                )
                self.store.finish_schedule_run(local_date, status, self.now())
                return RunResult(status=status)
            if outcome.status == "unconfigured":
                self.store.finish_schedule_run(local_date, "source_unconfigured", self.now())
                return RunResult(status="source_unconfigured")
            if outcome.status == "no_results":
                self.store.finish_schedule_run(local_date, "no_matches", self.now())
                return RunResult(status="no_matches")

            pending = self._new_or_lower_offers(outcome.offers)
            if not pending:
                self.store.finish_schedule_run(local_date, "no_new_offers", self.now())
                return RunResult(status="no_new_offers")
            batch = build_offer_batch(pending)
            if batch.oversized_offers:
                logger.warning(
                    "Skipped %s scheduled offers whose complete LINE message exceeds the text limit.",
                    len(batch.oversized_offers),
                )
            if not batch.messages:
                logger.error("No matching fare message fits the LINE text limit.")
                self.store.finish_schedule_run(local_date, "message_too_long", self.now())
                return RunResult(status="message_too_long")
            pushed = await self._push_message_batches(
                self.settings.line_user_id,
                batch.messages,
                context="scheduled search",
            )
            if not pushed:
                self.store.finish_schedule_run(local_date, "delivery_error", self.now())
                return RunResult(status="delivery_error")
            sent_at = self.now()
            status = "notified_partial" if has_source_error else "notified"
            self.store.finish_schedule_run(local_date, status, sent_at)
            delivered_count = sum(message.offer is not None for message in batch.messages)
            return RunResult(status=status, matches=delivered_count)
        except (LineApiError, FlightProviderError):
            logger.exception("Scheduled search could not complete.")
            self.store.finish_schedule_run(local_date, "delivery_error", self.now())
            return RunResult(status="delivery_error")
        except Exception:
            logger.exception("Unexpected scheduled-search error.")
            self.store.finish_schedule_run(local_date, "failed", self.now())
            return RunResult(status="failed")

    def _new_or_lower_offers(
        self, offers: tuple[PricedOffer, ...]
    ) -> tuple[PricedOffer, ...]:
        lowest_by_identity: dict[str, PricedOffer] = {}
        for priced in offers:
            identity = offer_identity(priced.offer)
            current = lowest_by_identity.get(identity)
            if current is None or priced.reference_total_twd < current.reference_total_twd:
                lowest_by_identity[identity] = priced

        pending: list[PricedOffer] = []
        for identity, priced in lowest_by_identity.items():
            previous = self.store.lowest_notified_price(identity)
            if previous is None or priced.reference_total_twd < previous:
                pending.append(priced)
        return tuple(sorted(pending, key=lambda item: item.reference_total_twd))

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
                await self.line.push_messages(
                    recipient_id, tuple(message.text for message in batch)
                )
            except LineApiError:
                logger.exception(
                    "%s push batch %s/%s failed; stopping remaining batches.",
                    context,
                    batch_index,
                    batch_count,
                )
                return False
            self._record_delivered_messages(batch, self.now())
        return True

    def _record_delivered_messages(
        self, messages: tuple[OutboundMessage, ...], sent_at: datetime
    ) -> None:
        for message in messages:
            if message.offer is not None:
                self.store.record_notified(
                    offer_identity(message.offer.offer),
                    message.offer.reference_total_twd,
                    sent_at,
                )

    async def maybe_run_missed_schedule(self, now: datetime | None = None) -> RunResult:
        current = (now or self.now()).astimezone(self.settings.timezone)
        scheduled_time = self.settings.daily_at
        if current.time().replace(tzinfo=None) < scheduled_time:
            return RunResult(status="not_due")
        return await self.run_daily_search(current)
