from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .config import Settings
from .constants import (
    CAROUSEL_MAX_PAGES,
    LINE_MAX_MESSAGE_OBJECTS,
    LINE_MAX_URI_CHARS,
    MAX_OUTGOING_MESSAGES,
)
from .models import OutboundMessage, PricedOffer, RouteSearchResult, SearchOutcome
from .pricing import (
    OVERSIZED_OFFER_WARNING,
    build_offer_bubble,
    build_offer_carousel,
    build_search_requests,
    build_status_bubble,
    carousel_alt_text,
    filter_offers,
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
FAILURE_DETAIL_TEXTS = {
    "error": "來源錯誤，暫時無法完成查價",
    "quota_exhausted": "查價額度已用盡，本次尚未完成查詢",
}
FAILURE_ANNOTATION_PREFIX = "⚠️ 部分航線未能完成查價："


def exceeds_message_limit(messages: tuple[OutboundMessage, ...]) -> bool:
    """Outgoing-message cap check performed before any delivery.

    Returns True when a query would send more than MAX_OUTGOING_MESSAGES
    messages. The over-limit policy is deliberately undecided; callers only
    log the condition, delivery behavior is unchanged.
    """
    return len(messages) > MAX_OUTGOING_MESSAGES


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
        self._airports_to_destination = {
            airport: destination.id
            for destination in settings.destinations.values()
            for airport in destination.airports
        }

    def now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=self.settings.timezone)
        return current.astimezone(self.settings.timezone)

    async def search(self, *, manual: bool = False) -> SearchOutcome:
        if not self.provider.configured:
            return SearchOutcome(status="unconfigured")
        requests = build_search_requests(self.settings, today=self.now().date())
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
            (result.destination_id, result.origin, result.destination): result
            for result in provider_results
        }
        matched: list[PricedOffer] = []
        route_results: list[RouteSearchResult] = []
        for request in requests:
            for origin in request.origins:
                for destination in request.destinations:
                    key = (request.destination_id, origin, destination)
                    result = by_key.get(key)
                    if result is None:
                        result = RouteSearchResult(
                            destination_id=request.destination_id,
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
                            destination_id=request.destination_id,
                            origin=origin,
                            destination=destination,
                            status="error",
                            error_message=f"Offer filtering failed: {error}",
                        )

        if matched:
            status = "results"
        elif any(
            result.status in {"error", "quota_exhausted"} for result in route_results
        ):
            status = "error"
        else:
            # No deliverable offer anywhere: either every covered route came
            # back empty, or the configured source covers none of the listed
            # destinations (all unsupported). Both are "no matches" for the
            # day — not a source-configuration problem.
            status = "no_results"
        return SearchOutcome(
            status=status,  # type: ignore[arg-type]
            offers=tuple(sorted(matched, key=lambda item: item.reference_total_twd)),
            route_results=tuple(route_results),
        )

    def format_push_messages(
        self, outcome: SearchOutcome
    ) -> tuple[OutboundMessage, ...]:
        """Messages the scheduled push would send for this outcome.

        One carousel per destination with any deliverable offer: pages are
        that destination's cheapest combinations, low price first, at most
        CAROUSEL_MAX_PAGES; costlier combinations beyond the cap are not
        shown. Route failures of a destination that got a message ride the
        same carousel as a trailing status bubble. Empty when there is
        nothing to push.
        """
        result_messages, oversized = self._compose_destination_carousels(outcome)
        if oversized:
            logger.warning(
                "Skipped %s offers whose booking link exceeds the LINE message limits.",
                len(oversized),
            )
        return tuple(result_messages)

    def format_outcome_messages(
        self, outcome: SearchOutcome
    ) -> tuple[OutboundMessage, ...]:
        """Immediate-query reply: exactly what the daily push would send.

        Falls back to a single text when there are no pushable carousels:
        the outcome's own failure story decides which text — quota, error, or
        plain no-content.
        """
        if not outcome.route_results:
            if outcome.status == "unconfigured":
                return (OutboundMessage(SOURCE_UNCONFIGURED_MESSAGE),)
            if outcome.status == "error":
                return (OutboundMessage(GLOBAL_ERROR_MESSAGE),)
            if outcome.status == "no_results":
                return (OutboundMessage(NO_PUSH_CONTENT_MESSAGE),)
        messages, oversized = self._compose_destination_carousels(outcome)
        if oversized:
            logger.warning(
                "Skipped %s immediate-query offers whose booking link exceeds "
                "the LINE message limits.",
                len(oversized),
            )
            messages.append(
                OutboundMessage(OVERSIZED_OFFER_WARNING.format(count=len(oversized)))
            )
        if messages:
            return tuple(messages)
        statuses = {result.status for result in outcome.route_results}
        if "error" in statuses:
            return (OutboundMessage(GLOBAL_ERROR_MESSAGE),)
        if "quota_exhausted" in statuses:
            return (OutboundMessage(QUOTA_EXHAUSTED_MESSAGE),)
        return (OutboundMessage(NO_PUSH_CONTENT_MESSAGE),)

    def _compose_destination_carousels(
        self, outcome: SearchOutcome
    ) -> tuple[list[OutboundMessage], list[PricedOffer]]:
        """Per-destination carousel messages, cheapest-first, plus dropped offers.

        A destination's cheapest CAROUSEL_MAX_PAGES deliverable combinations
        become one swiping message (links that cannot fit a LINE uri action
        are dropped before the cap, so the eight shown pages are the eight
        cheapest deliverable ones). Route failures of destinations that got a
        message ride along as a trailing status bubble inside it.

        Returns (messages ordered by each one's cheapest page, offers
        dropped for undeliverable links); a message whose whole payload
        cannot fit the LINE flex limit even after shedding its most
        expensive pages never reaches the return list, and its surviving
        pages are reported back as dropped.
        """
        deliverable: list[PricedOffer] = []
        oversized: list[PricedOffer] = []
        for priced in outcome.offers:
            if len(priced.offer.booking_url) > LINE_MAX_URI_CHARS:
                oversized.append(priced)
            else:
                deliverable.append(priced)

        # Airports of every candidate offer, including pages dropped as
        # oversized: those destinations participated in the batch, so their
        # route failures belong on the destination carousel's status bubble.
        participating_airports = frozenset(
            priced.offer.destination.upper() for priced in outcome.offers
        )
        annotations = self._destination_failure_annotations(
            outcome.route_results, participating_airports
        )
        messages: list[OutboundMessage] = []
        for destination_id, offers in self._group_offers_by_destination(
            tuple(deliverable)
        ):
            destination = self.settings.destinations[destination_id]
            annotation = annotations.get(destination_id)
            status_bubble = (
                (build_status_bubble(annotation),) if annotation is not None else ()
            )
            top = tuple(sorted(offers, key=lambda priced: priced.reference_total_twd))
            top = top[:CAROUSEL_MAX_PAGES]
            bubbles = [build_offer_bubble(priced) for priced in top]
            while bubbles and not flex_payload_fits(
                build_offer_carousel(tuple(bubbles) + status_bubble)
            ):
                # Shed the most expensive page first; the requirement caps a
                # destination at one message, so pages that cannot fit are
                # not displayed rather than re-batched.
                bubbles.pop()
            if not bubbles:
                # Even the cheapest page alone cannot fit the flex limit.
                oversized.extend(top)
                logger.warning(
                    "Destination %s produced no message fitting the LINE flex limit.",
                    destination.name,
                )
                continue
            if len(bubbles) < len(top):
                logger.warning(
                    "Destination %s dropped its %s costliest page(s) to fit the LINE flex limit.",
                    destination.name,
                    len(top) - len(bubbles),
                )
            pages = top[: len(bubbles)]
            payload = build_offer_carousel(tuple(bubbles) + status_bubble)
            messages.append(
                OutboundMessage(
                    text=carousel_alt_text(destination.name, pages),
                    offer=pages[0],
                    offers=pages,
                    flex=payload,
                )
            )
        messages.sort(key=lambda message: message.offer.reference_total_twd)  # type: ignore[union-attr]
        return messages, oversized

    def _group_offers_by_destination(
        self, offers: tuple[PricedOffer, ...]
    ) -> list[tuple[str, tuple[PricedOffer, ...]]]:
        """Group offers by destination id; groups ordered by their cheapest offer."""
        by_destination: dict[str, list[PricedOffer]] = {}
        for priced in offers:
            destination_id = self._airports_to_destination.get(
                priced.offer.destination.upper()
            )
            if destination_id is None:
                continue
            by_destination.setdefault(destination_id, []).append(priced)
        groups = [
            (
                destination_id,
                tuple(sorted(items, key=lambda priced: priced.reference_total_twd)),
            )
            for destination_id, items in by_destination.items()
        ]
        groups.sort(key=lambda pair: pair[1][0].reference_total_twd)
        return groups

    def _destination_failure_annotations(
        self,
        route_results: tuple[RouteSearchResult, ...],
        participating_airports: frozenset[str],
    ) -> dict[str, str]:
        """Per-destination ⚠️ annotation lines for failed routes (error/quota only;
        unsupported routes stay silent).

        Only destinations that participated in the batch are annotated — they
        contributed a page, or their page was dropped as oversized. A
        destination without any candidate offer gets no message at all, so
        its failures surface nowhere (push and immediate query show push
        content only).
        """
        details_by_destination: dict[str, list[str]] = {}
        for result in route_results:
            if result.status not in FAILURE_DETAIL_TEXTS:
                continue
            destination = self.settings.destinations.get(result.destination_id)
            if destination is None:
                continue
            if not participating_airports.intersection(destination.airports):
                continue
            route = f"{result.origin.upper()} ⇄ {result.destination.upper()}"
            details_by_destination.setdefault(result.destination_id, []).append(
                f"{route}：{FAILURE_DETAIL_TEXTS[result.status]}"
            )
        return {
            destination_id: f"{FAILURE_ANNOTATION_PREFIX}{'；'.join(details)}。"
            for destination_id, details in details_by_destination.items()
        }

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
            try:
                await self.line.reply(reply_token, QUERY_IN_PROGRESS_MESSAGE)
            except LineApiError:
                logger.exception("Immediate-query ACK reply failed; stopping delivery.")
                search_task.cancel()
                await asyncio.gather(search_task, return_exceptions=True)
                return
            outcome = await search_task
            slow_messages = self.format_outcome_messages(outcome)
            if exceeds_message_limit(slow_messages):
                logger.warning(
                    "Immediate query produced %s messages, above the %s-message outgoing limit; "
                    "no over-limit policy is configured yet, delivering as-is.",
                    len(slow_messages),
                    MAX_OUTGOING_MESSAGES,
                )
            await self._push_message_batches(
                recipient_id,
                slow_messages,
                context="immediate query",
            )
        else:
            messages = self.format_outcome_messages(outcome)
            if exceeds_message_limit(messages):
                logger.warning(
                    "Immediate query produced %s messages, above the %s-message outgoing limit; "
                    "no over-limit policy is configured yet, delivering as-is.",
                    len(messages),
                    MAX_OUTGOING_MESSAGES,
                )
            first_batch = messages[:LINE_MAX_MESSAGE_OBJECTS]
            try:
                await self.line.reply_messages(reply_token, first_batch)
            except LineApiError:
                logger.exception("Immediate-query first reply batch failed; stopping delivery.")
                return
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

            messages = self.format_push_messages(outcome)
            if not messages:
                if outcome.status == "results":
                    # Matches existed but none of them produced a deliverable
                    # message (undeliverable booking links / flex limits).
                    logger.error("No matching fare message fits the LINE message limits.")
                    self.store.finish_schedule_run(local_date, "message_too_long", self.now())
                    return RunResult(status="message_too_long")
                self.store.finish_schedule_run(local_date, "no_matches", self.now())
                return RunResult(status="no_matches")
            if exceeds_message_limit(messages):
                logger.warning(
                    "Scheduled search produced %s messages, above the %s-message outgoing limit; "
                    "no over-limit policy is configured yet, delivering as-is.",
                    len(messages),
                    MAX_OUTGOING_MESSAGES,
                )
            pushed = await self._push_message_batches(
                self.settings.line_user_id,
                messages,
                context="scheduled search",
            )
            if not pushed:
                self.store.finish_schedule_run(local_date, "delivery_error", self.now())
                return RunResult(status="delivery_error")
            sent_at = self.now()
            status = "notified_partial" if has_source_error else "notified"
            self.store.finish_schedule_run(local_date, status, sent_at)
            delivered_count = sum(len(message.offers) for message in messages)
            return RunResult(status=status, matches=delivered_count)
        except (LineApiError, FlightProviderError):
            logger.exception("Scheduled search could not complete.")
            self.store.finish_schedule_run(local_date, "delivery_error", self.now())
            return RunResult(status="delivery_error")
        except Exception:
            logger.exception("Unexpected scheduled-search error.")
            self.store.finish_schedule_run(local_date, "failed", self.now())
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
                logger.exception(
                    "%s push batch %s/%s failed; stopping remaining batches.",
                    context,
                    batch_index,
                    batch_count,
                )
                return False
        return True

    async def maybe_run_missed_schedule(self, now: datetime | None = None) -> RunResult:
        current = (now or self.now()).astimezone(self.settings.timezone)
        scheduled_time = self.settings.daily_at
        if current.time().replace(tzinfo=None) < scheduled_time:
            return RunResult(status="not_due")
        return await self.run_daily_search(current)
