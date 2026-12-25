from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Callable

from .bot.base import (
    InboundEvent,
    LINE_CHANNEL,
    Recipient,
    ReplyTarget,
    TELEGRAM_CHANNEL,
    TransportError,
    TransportRouter,
)
from .bot.commands import (
    CommandError,
    SlashCommand,
    is_removed_line_command,
    is_removed_telegram_command,
    is_removed_telegram_keyboard_text,
    parse_slash_command,
)
from .bot.message import (
    CarouselMessage,
    Message,
    StatusMessage,
)
# Message templates live in bot.texts; re-exported here because callers
# (api.py) and tests import them from travelbot.service.
from .bot.texts import (
    GLOBAL_ERROR_MESSAGE,
    LINE_HELP_MESSAGE,
    LINE_WELCOME_MESSAGE_TEMPLATE,
    NO_PUSH_CONTENT_MESSAGE,
    QUERY_IN_PROGRESS_MESSAGE,
    QUOTA_EXHAUSTED_MESSAGE,
    RATE_LIMITED_MESSAGE,
    SOURCE_UNCONFIGURED_MESSAGE,
    WELCOME_MESSAGE_TEMPLATE,
)
from .config import Settings
from .criteria import (
    SearchValidationError,
    default_criteria,
    normalize_stored_overrides,
    recover_effective_criteria,
    resolve_criteria,
    validate_criteria,
)
from .delivery import (
    DeliveryActions,
    RunResult,
    deliver_claimed_users,
)
from .models import (
    DateSearchResult,
    SearchCriteria,
    SearchOutcome,
    UserSearchSettings,
)
from .pricing import MAX_RESULT_OFFERS, select_outcome
from .provider import FlightProvider, FlightSourceNotConfigured
from .store import NotificationStore, mask_user_id
from .web_auth import LineWebAuth, build_settings_url

logger = logging.getLogger(__name__)


def notify_start_date(time_value: str, current: datetime) -> date:
    """Return the old /notify HH:MM start date rule (today if still ahead)."""
    today = current.date()
    return today if time_value > current.strftime("%H:%M") else today + timedelta(days=1)


class TravelBotService:
    def __init__(
        self,
        settings: Settings,
        provider: FlightProvider,
        transport: TransportRouter,
        store: NotificationStore,
        clock: Callable[[], datetime] | None = None,
        *,
        web_auth: LineWebAuth | None = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.transport = transport
        self.store = store
        self.web_auth = web_auth or LineWebAuth(store)
        self._clock = clock or (lambda: datetime.now(self.settings.timezone))
        self._search_lock = asyncio.Lock()
        self._cache: dict[tuple[object, ...], SearchOutcome] = {}
        self._skip_log_dates: dict[str, date] = {}
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._active_claims: dict[
            asyncio.Task[object], tuple[tuple[str, ...], date]
        ] = {}
        self._closing = False
        # One-time migration of legacy allowlist env values into SQLite. The
        # import flag makes repeated service construction a no-op.
        self.store.import_legacy_recipients_once(
            self.settings.legacy_line_user_ids,
            self.settings.legacy_telegram_chat_ids,
            self.now(),
        )

    def now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            return current.replace(tzinfo=self.settings.timezone)
        return current.astimezone(self.settings.timezone)

    def settings_url(self, recipient: Recipient) -> str:
        """Mint a fresh short-lived token URL for one recipient's settings page."""
        token = self.web_auth.issue_short_token(recipient.key, now=self.now())
        return build_settings_url(self.settings.public_base_url, token)

    def line_settings_url(self, user_id: str) -> str:
        """Mint a fresh short-lived token URL for one LINE user's settings page."""
        return self.settings_url(Recipient(LINE_CHANNEL, user_id))

    def telegram_settings_url(self, chat_id: str) -> str:
        """Mint a fresh short-lived token URL for one Telegram chat's page."""
        return self.settings_url(Recipient(TELEGRAM_CHANNEL, chat_id))

    async def close(self) -> None:
        """Stop accepting scheduled work and cancel in-flight push tasks."""
        self._closing = True
        entries = [
            (task, self._active_claims.get(task))
            for task in tuple(self._background_tasks)
        ]
        for task, _ in entries:
            task.cancel()
        if entries:
            await asyncio.gather(
                *(task for task, _ in entries), return_exceptions=True
            )
        for task, claim_info in entries:
            self._active_claims.pop(task, None)
            if claim_info is not None:
                self._clear_claimed_rows(*claim_info)
        self._background_tasks.clear()

    def get_user_search_settings(self, recipient: Recipient) -> UserSearchSettings:
        return self.store.get_user_search_settings(recipient.key)

    def _criteria_from_overrides(
        self,
        overrides: UserSearchSettings,
        *,
        today: date,
        user_id: str | None = None,
        persist_normalized: bool = True,
    ) -> SearchCriteria:
        normalized, changed = normalize_stored_overrides(overrides, today=today)
        if changed and user_id is not None and persist_normalized:
            try:
                self.store.save_user_search_settings(
                    user_id, normalized, self.now()
                )
            except ValueError:
                logger.warning(
                    "Could not persist normalized settings for %s.",
                    mask_user_id(user_id),
                    exc_info=True,
                )
        overrides = normalized
        try:
            return resolve_criteria(self.settings, overrides, today=today)
        except SearchValidationError as error:
            recovered = recover_effective_criteria(
                self.settings, overrides, today=today
            )
            logger.warning(
                "Stored settings for %s conflict with current config (%s); "
                "recovered criteria: destination=%s dates=%s..%s airlines=%s.",
                mask_user_id(user_id) if user_id else "daily group",
                error,
                recovered.destination,
                recovered.date_start.isoformat(),
                recovered.date_end.isoformat(),
                ",".join(recovered.airlines),
            )
            return recovered

    def effective_criteria(
        self,
        recipient: Recipient,
        *,
        today: date | None = None,
        persist_normalized: bool = True,
    ) -> SearchCriteria:
        local_today = today or self.now().date()
        return self._criteria_from_overrides(
            self.store.get_user_search_settings(recipient.key),
            today=local_today,
            user_id=recipient.key,
            persist_normalized=persist_normalized,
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
        enforce_rate_limit: bool = True,
    ) -> SearchOutcome:
        """Search once, reusing the day's cached result for the criteria.

        Each cache miss first tries direct flights (max_stops=0). Only a
        no_results outcome triggers one fallback provider call with
        max_stops=1; each provider call claims its own quota/rate event.
        `manual` is kept for callers to express intent; the daily quota is
        shared by scheduled, manual, and HTTP searches and is claimed only on
        a cache miss. Cache entries are keyed by (local date, full criteria).
        ``enforce_rate_limit=False`` is used by daily pushes: they still count
        as provider searches and write rate events, but are never blocked by
        the short-window limit.
        """
        def resolve_for(today: date) -> SearchCriteria:
            if criteria_factory is not None:
                resolved = criteria_factory(today)
            elif criteria is not None:
                resolved = criteria
            else:
                resolved = self.default_criteria_for_day(today=today)
            validate_criteria(resolved, today=today)
            return resolved

        current = self.now()
        local_date = current.date()
        effective = resolve_for(local_date)
        prechecked = self._precheck_outcome(local_date, effective)
        if prechecked is not None:
            return prechecked

        async with self._search_lock:
            # A long search can cross midnight while this request waits for
            # the lock. Recompute the date and dynamic default criteria so
            # the cache and quota always belong to the current local day.
            current = self.now()
            local_date = current.date()
            effective = resolve_for(local_date)
            prechecked = self._precheck_outcome(local_date, effective)
            if prechecked is not None:
                return prechecked
            outcome = await self._search_attempt(
                local_date,
                current,
                effective,
                enforce_rate_limit=enforce_rate_limit,
                max_stops=0,
            )
            if outcome.status == "no_results":
                # A slow direct provider call can cross midnight. Recompute
                # the current local day and criteria before charging the
                # fallback call or caching its result under the wrong day.
                previous_effective = effective
                current = self.now()
                local_date = current.date()
                effective = resolve_for(local_date)
                prechecked = self._precheck_outcome(local_date, effective)
                if prechecked is not None:
                    return prechecked
                if effective != previous_effective:
                    # A new day can change dynamic default dates; restart
                    # the new criteria with direct-only before any fallback.
                    outcome = await self._search_attempt(
                        local_date,
                        current,
                        effective,
                        enforce_rate_limit=enforce_rate_limit,
                        max_stops=0,
                    )
                if outcome.status == "no_results":
                    logger.info(
                        "No direct flights for %s->%s; retrying with "
                        "one stop.",
                        effective.origin,
                        effective.destination,
                    )
                    outcome = await self._search_attempt(
                        local_date,
                        current,
                        effective,
                        enforce_rate_limit=enforce_rate_limit,
                        max_stops=1,
                    )
            if outcome.status == "results":
                self._cache[self._cache_key(local_date, effective)] = outcome
            return outcome

    async def _search_attempt(
        self,
        local_date: date,
        current: datetime,
        criteria: SearchCriteria,
        *,
        enforce_rate_limit: bool,
        max_stops: int,
    ) -> SearchOutcome:
        """Claim one search event and run one provider call."""
        claim = self.store.claim_search(
            local_date,
            current,
            daily_limit=self.settings.daily_search_limit,
            max_queries=(
                self.settings.rate_limit.max_queries
                if enforce_rate_limit
                else None
            ),
            window_minutes=self.settings.rate_limit.window_minutes,
        )
        if claim == "quota_exhausted":
            return SearchOutcome(status="quota_exhausted")
        if claim == "rate_limited":
            return SearchOutcome(status="rate_limited")
        try:
            provider_results = await self.provider.search(
                criteria, now=current, max_stops=max_stops
            )
        except FlightSourceNotConfigured:
            return SearchOutcome(status="unconfigured")
        except Exception as error:
            logger.exception("Flight provider search failed.")
            return SearchOutcome(status="error", error_message=str(error))

        by_date = {
            item.departure_date: item
            for item in provider_results
            if item.departure_date == criteria.date_start
        }
        result = by_date.get(criteria.date_start)
        if result is None:
            result = DateSearchResult(
                departure_date=criteria.date_start,
                return_date=criteria.date_end,
                status="error",
                error_message="Provider omitted a requested date.",
            )
        return select_outcome((result,), max_offers=MAX_RESULT_OFFERS)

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

    def _precheck_outcome(
        self, local_date: date, criteria: SearchCriteria
    ) -> SearchOutcome | None:
        """Cache hit or unconfigured source, without claiming any quota."""
        cached = self._cached_outcome(local_date, criteria)
        if cached is not None:
            return cached
        if not self.provider.configured:
            return SearchOutcome(status="unconfigured")
        return None

    def _log_skip_once(
        self, key: str, local_date: date, message: str, *args: object
    ) -> None:
        if self._skip_log_dates.get(key) == local_date:
            return
        logger.warning(message, *args)
        self._skip_log_dates[key] = local_date

    def format_push_messages(
        self, channel: str, outcome: SearchOutcome
    ) -> tuple[Message, ...]:
        """Up to 4 carousel pages of offers (no failure-annotation page)."""
        if outcome.status != "results":
            return ()
        # Daily pushes only send carousels; a warning-only result means the
        # channel dropped every offer, which counts as "nothing to push".
        return tuple(
            message
            for message in self.transport.compose(channel, outcome)
            if isinstance(message, CarouselMessage)
        )

    def format_outcome_messages(
        self, channel: str, outcome: SearchOutcome
    ) -> tuple[Message, ...]:
        """Immediate-query reply: same content as the daily push, or a status text."""
        if outcome.status == "results":
            return self.transport.compose(channel, outcome)
        if outcome.status == "unconfigured":
            return (StatusMessage(SOURCE_UNCONFIGURED_MESSAGE),)
        if outcome.status == "quota_exhausted":
            return (StatusMessage(QUOTA_EXHAUSTED_MESSAGE),)
        if outcome.status == "rate_limited":
            return (StatusMessage(RATE_LIMITED_MESSAGE),)
        if outcome.status == "error":
            return (StatusMessage(GLOBAL_ERROR_MESSAGE),)
        return (StatusMessage(NO_PUSH_CONTENT_MESSAGE),)

    async def handle_immediate_query(
        self,
        target: ReplyTarget,
        recipient: Recipient,
    ) -> None:
        criteria_factory = lambda today: self.effective_criteria(
            recipient, today=today
        )
        current = self.now()
        local_date = current.date()
        criteria = criteria_factory(local_date)
        prechecked = self._precheck_outcome(local_date, criteria)
        if prechecked is not None:
            await self._reply_outcome(
                target, recipient, prechecked
            )
            return

        if (
            self.store.search_count(local_date)
            >= self.settings.daily_search_limit
        ):
            await self._reply_outcome(
                target,
                recipient,
                SearchOutcome(status="quota_exhausted"),
            )
            return

        if (
            self.store.recent_search_count(
                current, self.settings.rate_limit.window_minutes
            )
            >= self.settings.rate_limit.max_queries
        ):
            await self._reply_outcome(
                target,
                recipient,
                SearchOutcome(status="rate_limited"),
            )
            return

        # This request needs to scrape Google Flights. Acknowledge with the
        # reply target before starting; the result is delivered by push once
        # the search finishes.
        try:
            await self.transport.reply(
                target, (StatusMessage(QUERY_IN_PROGRESS_MESSAGE),)
            )
        except TransportError:
            logger.warning(
                "Immediate-query in-progress ACK failed; continuing search "
                "and attempting result delivery."
            )
        outcome = await self.search(
            manual=True,
            criteria_factory=criteria_factory,
            enforce_rate_limit=True,
        )
        messages = self.format_outcome_messages(recipient.channel, outcome)
        await self._push_message_batches(
            recipient,
            messages,
            context="immediate query",
        )

    async def _reply_outcome(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        outcome: SearchOutcome,
    ) -> None:
        messages = self.format_outcome_messages(recipient.channel, outcome)
        try:
            await self.transport.reply(target, messages)
        except TransportError:
            logger.exception(
                "Immediate-query reply failed; attempting push delivery."
            )
            await self._push_message_batches(
                recipient,
                messages,
                context="immediate query fallback",
            )
            return
        # A composed outcome is sent as a batch of 1-4 messages; one reply
        # carries the whole result and nothing remains to be pushed.

    async def handle_help_command(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        command: SlashCommand,
    ) -> None:
        """Handle LINE's /help command (Flex settings link + quick reply)."""
        if command.action != "help" or recipient.channel != LINE_CHANNEL:
            return
        try:
            await self.transport.reply(
                target,
                (
                    StatusMessage(
                        LINE_HELP_MESSAGE,
                        line_help_uri=self.line_settings_url(
                            recipient.user_id
                        ),
                    ),
                ),
            )
        except TransportError:
            logger.warning("Help reply failed.", exc_info=True)

    @staticmethod
    def _telegram_settings_markup(url: str) -> dict[str, object]:
        return {
            "inline_keyboard": [
                [{"text": "開啟設定", "url": url}]
            ]
        }

    def _telegram_transport(self) -> object | None:
        if TELEGRAM_CHANNEL not in self.transport:
            return None
        return self.transport[TELEGRAM_CHANNEL]

    async def _answer_telegram_callback(
        self, callback_query_id: str
    ) -> None:
        transport = self._telegram_transport()
        answer = getattr(transport, "answer_callback_query", None)
        if answer is None or not callback_query_id:
            return
        try:
            await answer(callback_query_id)
        except TransportError:
            logger.warning(
                "Telegram callback answer failed.", exc_info=True
            )

    async def handle_follow(
        self,
        target: ReplyTarget,
        recipient: Recipient | None = None,
    ) -> None:
        channel = recipient.channel if recipient is not None else target.channel
        message_template = (
            LINE_WELCOME_MESSAGE_TEMPLATE
            if channel == LINE_CHANNEL
            else WELCOME_MESSAGE_TEMPLATE
        )
        today = self.now().date()
        if recipient is not None:
            criteria = self.effective_criteria(
                recipient, today=today, persist_normalized=False
            )
        else:
            criteria = self.default_criteria_for_day(today=today)
        message = message_template.format(
            origin=criteria.origin,
            destination=criteria.destination,
        )
        try:
            if channel == TELEGRAM_CHANNEL:
                user_id = (
                    recipient.user_id
                    if recipient is not None
                    else target.user_id or target.key
                )
                await self.transport.reply(
                    target,
                    (
                        StatusMessage(
                            message,
                            reply_markup=self._telegram_settings_markup(
                                self.telegram_settings_url(user_id)
                            ),
                        ),
                    ),
                )
            else:
                await self.transport.reply(target, (StatusMessage(message),))
        except TransportError:
            logger.warning("Follow welcome reply failed.", exc_info=True)

    async def handle_inbound(self, event: InboundEvent) -> None:
        """Dispatch a normalized inbound event through the shared pipeline."""
        is_telegram = event.recipient.channel == TELEGRAM_CHANNEL
        is_line = event.recipient.channel == LINE_CHANNEL
        if event.kind == "unfollow":
            self.store.unregister_recipient(
                event.recipient.channel, event.recipient.user_id
            )
            return
        if is_line and event.kind == "postback":
            # LINE's old date-picker postbacks are too late to be processed
            # and must not re-register a previously unfollowed user.
            return
        if is_line and is_removed_line_command(event.text):
            # Removed commands (including old /query) are pure no-ops: ignore
            # before the recipient registry is touched, before parsing/reply.
            return
        if is_telegram:
            if event.kind == "callback":
                # Old calendar/setting callbacks are answer-only no-ops and
                # must not register the sender.
                await self._answer_telegram_callback(
                    event.callback_query_id
                )
                return
            if event.kind == "message" and (
                is_removed_telegram_command(event.text)
                or is_removed_telegram_keyboard_text(event.text)
            ):
                return

        # Every accepted one-to-one event registers the sender for daily
        # pushes, even when the text/command itself is ignored.
        self.store.register_recipient(
            event.recipient.channel,
            event.recipient.user_id,
            self.now(),
        )

        if event.kind == "welcome":
            if event.target is not None:
                await self.handle_follow(event.target, event.recipient)
            return
        if event.kind == "postback":
            return
        if event.kind == "callback":
            return
        if event.target is None:
            return
        try:
            command = parse_slash_command(
                event.text, channel=event.recipient.channel
            )
            if command is None:
                return
            if command.action == "result":
                await self.handle_immediate_query(event.target, event.recipient)
                return
            await self.handle_help_command(
                event.target, event.recipient, command
            )
        except CommandError as error:
            try:
                await self.transport.reply(
                    event.target, (StatusMessage(str(error)),)
                )
            except TransportError:
                logger.exception("Could not send command error reply.")
        except Exception:
            logger.exception("Could not process inbound event.")

    def _configured_channels(self) -> tuple[str, ...]:
        return tuple(
            channel
            for channel in self.transport.channels
            if self.transport.configured(channel)
        )

    def _task_done(self, task: asyncio.Task[object]) -> None:
        self._background_tasks.discard(task)
        self._active_claims.pop(task, None)

    def _clear_claimed_rows(
        self, claimed: tuple[str, ...], local_date: date
    ) -> None:
        try:
            for key in claimed:
                self.store.delete_daily_push_state_if_claimed(
                    key, local_date
                )
        except Exception:
            logger.warning(
                "Could not clear cancelled daily-push claims.",
                exc_info=True,
            )

    async def _claim_due_for(
        self, current: datetime
    ) -> tuple[tuple[str, ...], date, str]:
        local_date = current.date()
        hhmm = current.strftime("%H:%M")
        channels = self._configured_channels()
        if not channels:
            return (), local_date, hhmm
        claimed = self.store.claim_due_notify_users(
            local_date,
            hhmm,
            current,
            allowed_channels=channels,
        )
        return claimed, local_date, hhmm

    async def tick_due_notifications(
        self, now: datetime | None = None
    ) -> RunResult:
        """Lightweight per-minute tick: claim due users and schedule delivery."""
        if self._closing:
            return RunResult(status="closing")
        if not self.provider.configured:
            return RunResult(status="source_unconfigured")
        current = (now or self.now()).astimezone(self.settings.timezone)
        claimed, local_date, hhmm = await self._claim_due_for(current)
        if not claimed:
            return RunResult(status="no_due_users")
        task = asyncio.create_task(
            self._deliver_claimed_users_safely(
                claimed,
                local_date=local_date,
                hhmm=hhmm,
                current=current,
            )
        )
        self._background_tasks.add(task)
        self._active_claims[task] = (claimed, local_date)
        task.add_done_callback(self._task_done)
        return RunResult(status="claimed", matches=len(claimed))

    async def _deliver_claimed_users_safely(
        self,
        claimed: tuple[str, ...],
        *,
        local_date: date,
        hhmm: str,
        current: datetime,
    ) -> None:
        try:
            await self._deliver_with_cleanup(
                claimed,
                local_date=local_date,
                hhmm=hhmm,
                current=current,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Daily notify delivery task failed.")
            self._finish_states_for(claimed, local_date, "failed")

    async def _deliver_with_cleanup(
        self,
        claimed: tuple[str, ...],
        *,
        local_date: date,
        hhmm: str,
        current: datetime,
    ) -> RunResult:
        try:
            return await deliver_claimed_users(
                self._delivery_actions(),
                claimed,
                local_date=local_date,
                hhmm=hhmm,
                current=current,
            )
        except asyncio.CancelledError:
            self._clear_claimed_rows(claimed, local_date)
            raise

    def _delivery_actions(self) -> DeliveryActions:
        """Bind the delivery state machine to this service, per run.

        Fresh per delivery so tests can override e.g.
        ``format_push_messages`` between runs and the machine sees the
        override.
        """
        return DeliveryActions(
            provider_configured=lambda: self.provider.configured,
            channel_configured=self.transport.configured,
            build_criteria=self._criteria_from_overrides,
            search=lambda criteria_factory: self.search(
                manual=False,
                criteria_factory=criteria_factory,
                enforce_rate_limit=False,
            ),
            format_push_messages=self.format_push_messages,
            push_batches=self._push_message_batches,
            finish_states=self._finish_states_for,
            now=self.now,
            store=self.store,
        )

    async def run_daily_search(
        self, now: datetime | None = None, *, scheduled: bool = True
    ) -> RunResult:
        """Synchronously deliver all users due at ``now`` (for manual/test use)."""
        if not self.provider.configured:
            return RunResult(status="source_unconfigured")
        current = (now or self.now()).astimezone(self.settings.timezone)
        claimed, local_date, hhmm = await self._claim_due_for(current)
        if not claimed:
            return RunResult(status="no_due_users")
        return await self._deliver_with_cleanup(
            claimed,
            local_date=local_date,
            hhmm=hhmm,
            current=current,
        )

    def _finish_states_for(
        self,
        keys: list[str] | tuple[str, ...],
        local_date: date,
        status: str,
    ) -> None:
        now = self.now()
        for key in keys:
            self.store.update_daily_push_state(key, local_date, status, now)

    async def _push_message_batches(
        self,
        recipient: Recipient,
        messages: tuple[Message, ...],
        context: str,
    ) -> bool:
        if not messages:
            return True
        try:
            await self.transport.push(recipient, messages)
        except TransportError:
            logger.warning(
                "%s push failed.",
                context,
                exc_info=True,
            )
            return False
        return True

    def _recipient_registry(self) -> tuple[Recipient, ...]:
        """All registered recipients across channels, in registration order."""
        return tuple(
            Recipient(channel, user_id)
            for channel, user_id in self.store.list_recipients()
        )
