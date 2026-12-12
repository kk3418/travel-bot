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
    effective_monitors,
    filter_offers,
    offer_identity,
)
from .provider import FlightProvider, FlightProviderError, FlightSourceNotConfigured
from .store import NotificationStore
from .line import LineClient, LineApiError, flex_payload_fits

logger = logging.getLogger(__name__)
SOURCE_UNCONFIGURED_MESSAGE = "目前尚未設定可用查價來源，無法查詢機票"
QUERY_IN_PROGRESS_MESSAGE = "查詢中，完成後會再傳送結果。"
REPLY_TIMEOUT_SECONDS = 40
NO_RESULTS_MESSAGE = "{location}：查無符合條件的機票。"
LOCATION_UNSUPPORTED_MESSAGE = "{location}：尚無可用查價來源（航線未營運或未涵蓋）。"
FAILURE_DETAIL_TEXTS = {
    "error": "來源錯誤，暫時無法完成查價",
    "quota_exhausted": "查價額度已用盡，本次尚未完成查詢",
}
FAILURE_ANNOTATION_PREFIX = "⚠️ 部分航線未能完成查價："
GLOBAL_ERROR_MESSAGE = "查詢暫時無法完成，請稍後再試。"


def exceeds_message_limit(messages: tuple[OutboundMessage, ...]) -> bool:
    """Outgoing-message cap check performed before any delivery.

    Returns True when a query would send more than MAX_OUTGOING_MESSAGES
    messages. The over-limit policy is deliberately undecided; callers only
    log the condition, delivery behavior is unchanged.
    """
    return len(messages) > MAX_OUTGOING_MESSAGES


def _failure_details(results: tuple[RouteSearchResult, ...] | list[RouteSearchResult]) -> list[str]:
    details: list[str] = []
    for result in results:
        if result.status not in FAILURE_DETAIL_TEXTS:
            continue
        route = f"{result.origin.upper()} ⇄ {result.destination.upper()}"
        details.append(f"{route}：{FAILURE_DETAIL_TEXTS[result.status]}")
    return details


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
        self._monitors = {monitor.id: monitor for monitor in effective_monitors(settings)}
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

    def format_outcome_messages(
        self, outcome: SearchOutcome
    ) -> tuple[OutboundMessage, ...]:
        if not outcome.route_results:
            if outcome.status == "unconfigured":
                return (OutboundMessage(SOURCE_UNCONFIGURED_MESSAGE),)
            if outcome.status == "error":
                return (OutboundMessage(GLOBAL_ERROR_MESSAGE),)
            if outcome.status == "no_results":
                return (OutboundMessage("查無符合條件的機票"),)
        result_messages, status_messages, oversized = self._compose_region_carousels(
            outcome, self._lowest_offer_per_location(outcome), include_status=True
        )
        messages: list[OutboundMessage] = [
            message
            for _, message in sorted(result_messages, key=lambda item: item[0])
        ]
        messages.extend(status_messages)
        if oversized:
            logger.warning(
                "Skipped %s immediate-query offers whose booking link exceeds the LINE message limits.",
                len(oversized),
            )
            messages.append(
                OutboundMessage(OVERSIZED_OFFER_WARNING.format(count=len(oversized)))
            )
        if not messages:
            return (OutboundMessage("無法完整顯示查詢結果，請稍後再試。"),)
        return tuple(messages)

    def _destination_of_result(
        self, result: RouteSearchResult
    ) -> str | None:
        monitor = self._monitors.get(result.monitor_id)
        if monitor is not None:
            return monitor.destination
        return self._airports_to_destination.get(result.destination.upper())

    def _compose_region_carousels(
        self,
        outcome: SearchOutcome,
        offers: tuple[PricedOffer, ...],
        *,
        include_status: bool,
    ) -> tuple[list[tuple[int, OutboundMessage]], list[OutboundMessage], list[PricedOffer]]:
        """Region-grouped carousel messages, cheapest-first, plus status texts.

        A region's offers form one swiping message; pages are cheapest-first
        and a region with more than CAROUSEL_MAX_PAGES pages is split into
        additional carousels without dropping or duplicating offers. Route
        failures of locations that participated in the batch — pages
        delivered or skipped as oversized — ride along as a trailing status
        bubble inside the same carousel. `include_status=False` (scheduled
        push) emits carousels only: locations without any candidate offer
        are silent there.

        Returns (result_messages, status_messages, oversized_offers);
        oversized offers whose booking link cannot fit a LINE uri action are
        reported back so callers can warn without notifying them.
        """
        deliverable: list[PricedOffer] = []
        oversized: list[PricedOffer] = []
        for priced in offers:
            if len(priced.offer.booking_url) > LINE_MAX_URI_CHARS:
                oversized.append(priced)
            else:
                deliverable.append(priced)

        result_messages: list[tuple[int, OutboundMessage]] = []
        # Airports of every candidate offer, including pages skipped as
        # oversized: those locations participated in the batch, so their
        # route failures belong on the region carousel's status bubble —
        # the status-text loop below skips them via the same set.
        participating_airports = frozenset(
            priced.offer.destination.upper() for priced in offers
        )
        annotations = self._region_failure_annotations(
            outcome.route_results, participating_airports
        )
        for region, region_offers in self._group_offers_by_region(
            tuple(deliverable)
        ):
            annotation = annotations.get(region)
            status_bubble = (
                (build_status_bubble(annotation),) if annotation is not None else ()
            )
            chunks, unfittable = self._fit_carousel_chunks(
                region_offers, status_bubble
            )
            oversized.extend(unfittable)
            for index, chunk in enumerate(chunks):
                bubbles = tuple(build_offer_bubble(priced) for priced in chunk)
                if index == len(chunks) - 1 and status_bubble:
                    bubbles = bubbles + status_bubble
                message = OutboundMessage(
                    text=carousel_alt_text(region, tuple(chunk)),
                    offer=chunk[0],
                    offers=tuple(chunk),
                    flex=build_offer_carousel(bubbles),
                )
                result_messages.append((chunk[0].reference_total_twd, message))

        status_messages: list[OutboundMessage] = []
        if include_status:
            for _, name, results in self._location_groups(outcome.route_results):
                airports = {result.destination.upper() for result in results}
                if participating_airports & airports:
                    # The location participated in the batch (its page was
                    # delivered, or skipped as oversized); no separate status
                    # text for it — failures already ride the region bubble.
                    continue
                if any(result.status == "ok" for result in results):
                    status_messages.append(
                        OutboundMessage(NO_RESULTS_MESSAGE.format(location=name))
                    )
                elif any(
                    result.status in FAILURE_DETAIL_TEXTS for result in results
                ):
                    status_messages.append(
                        OutboundMessage(
                            f"{name}：{'；'.join(_failure_details(results))}。"
                        )
                    )
                else:
                    status_messages.append(
                        OutboundMessage(LOCATION_UNSUPPORTED_MESSAGE.format(location=name))
                    )
        return result_messages, status_messages, oversized

    def _group_offers_by_region(
        self, offers: tuple[PricedOffer, ...]
    ) -> list[tuple[str, tuple[PricedOffer, ...]]]:
        """Group offers by destination region; pages cheapest-first within a
        region, regions ordered by their cheapest offer."""
        by_region: dict[str, list[PricedOffer]] = {}
        for priced in offers:
            destination_id = self._airports_to_destination.get(
                priced.offer.destination.upper()
            )
            if destination_id is None:
                continue
            region = self.settings.destinations[destination_id].region
            by_region.setdefault(region, []).append(priced)
        groups = [
            (
                region,
                tuple(sorted(items, key=lambda priced: priced.reference_total_twd)),
            )
            for region, items in by_region.items()
        ]
        groups.sort(key=lambda pair: pair[1][0].reference_total_twd)
        return groups

    def _fit_carousel_chunks(
        self,
        region_offers: tuple[PricedOffer, ...],
        status_bubble: tuple[dict[str, object], ...] = (),
    ) -> tuple[list[tuple[PricedOffer, ...]], list[PricedOffer]]:
        """Split a region's pages into carousel chunks that each fit LINE's
        flex JSON limit on top of the CAROUSEL_MAX_PAGES cap.

        The status bubble is measured along with every chunk (conservatively;
        it only rides the final one). A page that cannot fit even alone is
        skipped and reported back, so one oversized offer never blocks the
        region's other pages — the guarantee the old per-location text
        layout enforced with its 5,000-unit message check.
        """
        chunks: list[tuple[PricedOffer, ...]] = []
        skipped: list[PricedOffer] = []
        pending = list(region_offers)
        while pending:
            take = min(CAROUSEL_MAX_PAGES, len(pending))
            while take > 1 and not self._chunk_fits(
                tuple(pending[:take]), status_bubble
            ):
                take -= 1
            if not self._chunk_fits(tuple(pending[:take]), status_bubble):
                skipped.append(pending[0])
                pending = pending[1:]
                continue
            chunks.append(tuple(pending[:take]))
            pending = pending[take:]
        return chunks, skipped

    def _chunk_fits(
        self,
        chunk: tuple[PricedOffer, ...],
        status_bubble: tuple[dict[str, object], ...],
    ) -> bool:
        bubbles = tuple(build_offer_bubble(priced) for priced in chunk)
        return flex_payload_fits(build_offer_carousel(bubbles + status_bubble))

    def _region_failure_annotations(
        self,
        route_results: tuple[RouteSearchResult, ...],
        participating_airports: frozenset[str],
    ) -> dict[str, str]:
        """Per-region ⚠️ annotation lines for failed routes (error/quota only;
        unsupported routes stay silent).

        Only locations that participated in the batch are annotated there —
        they contributed a page, or their page was skipped as oversized (the
        status-text loop skips those locations through the same airport set,
        so their failures surface exactly once, on the bubble). A location
        without any candidate offer reports its failures through its own
        status text instead.
        """
        details_by_region: dict[str, list[str]] = {}
        for result in route_results:
            if result.status not in FAILURE_DETAIL_TEXTS:
                continue
            destination_id = self._destination_of_result(result)
            if destination_id is None:
                continue
            destination = self.settings.destinations[destination_id]
            if not participating_airports.intersection(destination.airports):
                continue
            region = destination.region
            route = f"{result.origin.upper()} ⇄ {result.destination.upper()}"
            details_by_region.setdefault(region, []).append(
                f"{route}：{FAILURE_DETAIL_TEXTS[result.status]}"
            )
        return {
            region: f"{FAILURE_ANNOTATION_PREFIX}{'；'.join(details)}。"
            for region, details in details_by_region.items()
        }

    def _location_groups(
        self, route_results: tuple[RouteSearchResult, ...]
    ) -> list[tuple[str, str, tuple[RouteSearchResult, ...]]]:
        """Group route results by destination (location), preserving request order."""
        ordered: list[str] = []
        groups: dict[str, list[RouteSearchResult]] = {}
        for result in route_results:
            destination_id = self._destination_of_result(result)
            if destination_id is None:
                continue
            if destination_id not in groups:
                groups[destination_id] = []
                ordered.append(destination_id)
            groups[destination_id].append(result)
        return [
            (
                destination_id,
                self.settings.destinations[destination_id].name,
                tuple(groups[destination_id]),
            )
            for destination_id in ordered
        ]

    def _lowest_offer_per_location(
        self, outcome: SearchOutcome
    ) -> tuple[PricedOffer, ...]:
        """Only each location's lowest offer participates in scheduled dedup."""
        lowest_by_location: dict[str, PricedOffer] = {}
        for priced in outcome.offers:
            destination_id = self._airports_to_destination.get(
                priced.offer.destination.upper()
            )
            if destination_id is None:
                continue
            current = lowest_by_location.get(destination_id)
            if current is None or priced.reference_total_twd < current.reference_total_twd:
                lowest_by_location[destination_id] = priced
        return tuple(
            sorted(lowest_by_location.values(), key=lambda item: item.reference_total_twd)
        )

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

            pending = self._new_or_lower_offers(
                self._lowest_offer_per_location(outcome)
            )
            if not pending:
                self.store.finish_schedule_run(local_date, "no_new_offers", self.now())
                return RunResult(status="no_new_offers")
            result_messages, _, oversized = self._compose_region_carousels(
                outcome, tuple(pending), include_status=False
            )
            if oversized:
                logger.warning(
                    "Skipped %s scheduled offers whose booking link exceeds the LINE message limits.",
                    len(oversized),
                )
            messages: list[OutboundMessage] = [
                message
                for _, message in sorted(result_messages, key=lambda item: item[0])
            ]
            if not messages:
                logger.error("No matching fare message fits the LINE message limits.")
                self.store.finish_schedule_run(local_date, "message_too_long", self.now())
                return RunResult(status="message_too_long")
            if exceeds_message_limit(tuple(messages)):
                logger.warning(
                    "Scheduled search produced %s messages, above the %s-message outgoing limit; "
                    "no over-limit policy is configured yet, delivering as-is.",
                    len(messages),
                    MAX_OUTGOING_MESSAGES,
                )
            pushed = await self._push_message_batches(
                self.settings.line_user_id,
                tuple(messages),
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
                await self.line.push_messages(recipient_id, batch)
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
            delivered = message.offers or (
                (message.offer,) if message.offer is not None else ()
            )
            for priced in delivered:
                self.store.record_notified(
                    offer_identity(priced.offer),
                    priced.reference_total_twd,
                    sent_at,
                )

    async def maybe_run_missed_schedule(self, now: datetime | None = None) -> RunResult:
        current = (now or self.now()).astimezone(self.settings.timezone)
        scheduled_time = self.settings.daily_at
        if current.time().replace(tzinfo=None) < scheduled_time:
            return RunResult(status="not_due")
        return await self.run_daily_search(current)
