from __future__ import annotations

import asyncio
import calendar
import logging
import re
from dataclasses import dataclass, replace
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
from .bot.commands import CommandError, SlashCommand, parse_slash_command
from .bot.message import (
    CarouselMessage,
    LineDatePickerAction,
    LineMenu,
    Message,
    StatusMessage,
)
from .config import Settings
from .criteria import (
    SearchValidationError,
    default_criteria,
    normalize_airline_code,
    normalize_airlines,
    normalize_destination,
    normalize_stored_overrides,
    parse_date_value,
    recover_effective_criteria,
    repair_user_settings,
    resolve_criteria,
    validate_criteria,
)
from .models import (
    DateSearchResult,
    SearchCriteria,
    SearchOutcome,
    UserSearchSettings,
)
from .pricing import MAX_RESULT_OFFERS, build_search_plan, select_outcome
from .provider import FlightProvider, FlightProviderError, FlightSourceNotConfigured
from .store import NotificationStore

logger = logging.getLogger(__name__)
SOURCE_UNCONFIGURED_MESSAGE = "目前尚未設定可用查價來源，無法查詢機票"
QUERY_IN_PROGRESS_MESSAGE = "查詢中，完成後會再傳送結果。"
NO_PUSH_CONTENT_MESSAGE = "今日無符合條件的推播內容。"
QUOTA_EXHAUSTED_MESSAGE = "查價額度已用盡，請明天再試。"
RATE_LIMITED_MESSAGE = "查詢次數過多，請稍後再試。"
GLOBAL_ERROR_MESSAGE = "查詢暫時無法完成，請稍後再試。"
WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    "可用指令：\n"
    "/query — 立即查詢目前設定\n"
    "/destination [3碼IATA] — 查看或設定目的地\n"
    "/airlines — 查看或設定航空公司清單\n"
    "/dates [出發日] [回程日] — 查看或設定出發與回程日期\n"
    "/notify [HH:MM|off] — 查看或設定每日推播時間（24 小時制）\n"
    "/reset — 清除個人設定，回復預設"
)
TELEGRAM_WELCOME_MESSAGE_TEMPLATE = WELCOME_MESSAGE_TEMPLATE
TELEGRAM_DESTINATION_PROMPT_TEMPLATE = (
    "目前旅遊目的地：{destination}（出發地：{origin}）。\n"
    "請回覆新的目的地（3 碼 IATA，例如 KIX）。"
)
TELEGRAM_DATES_START_PROMPT_TEMPLATE = (
    "目前出發日期：{date_start}（回程日期：{date_end}）。\n"
    "請選擇或回覆出發日期（YYYY-MM-DD）。"
)
TELEGRAM_DATES_END_PROMPT_TEMPLATE = (
    "出發日期：{date_start}。\n"
    "請選擇或回覆回程日期（YYYY-MM-DD）。"
)
AIRLINES_ADD_PROMPT = "請回覆要新增的航空公司代碼（2 碼英數，例如 CI）。"
AIRLINES_AT_LEAST_ONE_MESSAGE = "至少需保留 1 家航空公司。"
_TELEGRAM_REMOVE_KEYBOARD: dict[str, object] = {"remove_keyboard": True}
_LINE_INTERACTIVE_MIN_DATE = date(1900, 1, 1)
_LINE_INTERACTIVE_MAX_START_DATE = date(2100, 12, 30)
_LINE_INTERACTIVE_MAX_END_DATE = date(2100, 12, 31)
_LINE_DATES_START_PICKER_DATA = "line_settings:dates_start"
_LINE_DATES_END_PICKER_DATA = "line_settings:dates_end"
_LINE_DATES_START_PICKER_LABEL = "選擇出發日期"
_LINE_DATES_END_PICKER_LABEL = "選擇回程日期"
_TELEGRAM_DATE_BUTTON_DAYS = 14
_TELEGRAM_CALENDAR_MAX_MONTHS = 12
_TELEGRAM_CALENDAR_NAV_PREFIX = "tgd:n:"
_TELEGRAM_CALENDAR_DAY_PREFIX = "tgd:d:"
_TELEGRAM_CALENDAR_NOOP = "tgd:x"
_TELEGRAM_CALENDAR_WEEKDAYS = ("日", "一", "二", "三", "四", "五", "六")


@dataclass(frozen=True)
class _PendingTelegramSetting:
    action: str
    date_start: date | None = None


@dataclass(frozen=True)
class _PendingLineSetting:
    action: str
    date_start: date | None = None


def _force_reply_markup(placeholder: str) -> dict[str, object]:
    return {
        "force_reply": True,
        "input_field_placeholder": placeholder,
    }


def _telegram_date_keyboard(start_date: date) -> dict[str, object]:
    buttons: list[dict[str, str]] = []
    for offset in range(_TELEGRAM_DATE_BUTTON_DAYS):
        try:
            value = start_date + timedelta(days=offset)
        except OverflowError:
            break
        buttons.append({"text": value.isoformat()})
    rows = [buttons[index : index + 4] for index in range(0, len(buttons), 4)]
    return {
        "keyboard": rows,
        "one_time_keyboard": True,
        "resize_keyboard": True,
    }


def _add_calendar_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) + months
    year, month_zero = divmod(total, 12)
    month = month_zero + 1
    if year < 1 or year > 9999:
        raise OverflowError("resulting date is out of range")
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _calendar_month(day: date) -> date:
    return date(day.year, day.month, 1)


def _shift_calendar_month(month: date, delta: int) -> date:
    try:
        return _add_calendar_months(month, delta)
    except (OverflowError, ValueError):
        return month


def _parse_calendar_month(data: str) -> date | None:
    if not data.startswith(_TELEGRAM_CALENDAR_NAV_PREFIX):
        return None
    raw = data[len(_TELEGRAM_CALENDAR_NAV_PREFIX) :]
    match = re.fullmatch(r"(\d{4})-(\d{2})", raw)
    if match is None:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    try:
        return date(year, month, 1)
    except ValueError:
        return None


def _parse_calendar_day(data: str) -> date | None:
    if not data.startswith(_TELEGRAM_CALENDAR_DAY_PREFIX):
        return None
    raw = data[len(_TELEGRAM_CALENDAR_DAY_PREFIX) :]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _telegram_calendar_button(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


def _telegram_calendar_keyboard(today: date, view_month: date) -> dict[str, object]:
    max_date = _add_calendar_months(today, _TELEGRAM_CALENDAR_MAX_MONTHS)
    view = _calendar_month(view_month)
    prev_month = _shift_calendar_month(view, -1)
    next_month = _shift_calendar_month(view, 1)
    rows: list[list[dict[str, str]]] = [
        [
            _telegram_calendar_button(
                "◀",
                f"{_TELEGRAM_CALENDAR_NAV_PREFIX}{prev_month:%Y-%m}",
            ),
            _telegram_calendar_button(
                f"{view.year}年{view.month}月", _TELEGRAM_CALENDAR_NOOP
            ),
            _telegram_calendar_button(
                "▶",
                f"{_TELEGRAM_CALENDAR_NAV_PREFIX}{next_month:%Y-%m}",
            ),
        ],
        [
            _telegram_calendar_button(weekday, _TELEGRAM_CALENDAR_NOOP)
            for weekday in _TELEGRAM_CALENDAR_WEEKDAYS
        ],
    ]
    first_weekday = (calendar.weekday(view.year, view.month, 1) + 1) % 7
    cells = [
        _telegram_calendar_button("·", _TELEGRAM_CALENDAR_NOOP)
        for _ in range(first_weekday)
    ]
    days_in_month = calendar.monthrange(view.year, view.month)[1]
    for day in range(1, days_in_month + 1):
        current = date(view.year, view.month, day)
        if today <= current <= max_date:
            data = f"{_TELEGRAM_CALENDAR_DAY_PREFIX}{current.isoformat()}"
        else:
            data = _TELEGRAM_CALENDAR_NOOP
        cells.append(_telegram_calendar_button(str(day), data))
    while len(cells) % 7:
        cells.append(_telegram_calendar_button("·", _TELEGRAM_CALENDAR_NOOP))
    for index in range(0, len(cells), 7):
        rows.append(cells[index : index + 7])
    return {"inline_keyboard": rows}


def _telegram_airline_keyboard(codes: tuple[str, ...]) -> dict[str, object]:
    buttons = [
        {"text": f"/airlines toggle {code}"} for code in codes
    ] + [
        {"text": "/airlines add"},
        {"text": "/airlines reset"},
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    return {
        "keyboard": rows,
        "one_time_keyboard": True,
        "resize_keyboard": True,
    }


@dataclass(frozen=True)
class RunResult:
    status: str
    matches: int = 0


class TravelBotService:
    def __init__(
        self,
        settings: Settings,
        provider: FlightProvider,
        transport: TransportRouter,
        store: NotificationStore,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.transport = transport
        self.store = store
        self._clock = clock or (lambda: datetime.now(self.settings.timezone))
        self._search_lock = asyncio.Lock()
        self._cache: dict[tuple[object, ...], SearchOutcome] = {}
        self._skip_log_dates: dict[str, date] = {}
        self._pending_telegram_settings: dict[str, _PendingTelegramSetting] = {}
        self._telegram_callback_locks: dict[str, asyncio.Lock] = {}
        self._pending_line_settings: dict[str, _PendingLineSetting] = {}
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
    ) -> SearchCriteria:
        normalized, changed = normalize_stored_overrides(overrides, today=today)
        if changed and user_id is not None:
            try:
                self.store.save_user_search_settings(
                    user_id, normalized, self.now()
                )
            except ValueError:
                logger.warning(
                    "Could not persist normalized settings for %s.",
                    _mask_user_id(user_id),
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
                _mask_user_id(user_id) if user_id else "daily group",
                error,
                recovered.destination,
                recovered.date_start.isoformat(),
                recovered.date_end.isoformat(),
                ",".join(recovered.airlines),
            )
            return recovered

    def effective_criteria(
        self, recipient: Recipient, *, today: date | None = None
    ) -> SearchCriteria:
        local_today = today or self.now().date()
        return self._criteria_from_overrides(
            self.store.get_user_search_settings(recipient.key),
            today=local_today,
            user_id=recipient.key,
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

        `manual` is kept for callers to express intent; the daily quota is
        shared by scheduled, manual, and HTTP searches and is claimed only on
        a cache miss. Cache entries are keyed by (local date, full criteria).
        ``enforce_rate_limit=False`` is used by daily pushes: they still count
        as provider searches but are never blocked by the short-window limit.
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
                tuple(normalized), max_offers=MAX_RESULT_OFFERS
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
        cached = self._cached_outcome(local_date, criteria)
        if cached is not None:
            await self._reply_outcome(
                target, recipient, cached
            )
            return

        if not self.provider.configured:
            await self._reply_outcome(
                target,
                recipient,
                SearchOutcome(status="unconfigured"),
            )
            return

        plan = build_search_plan(self.settings, criteria, today=local_date)
        if not plan.departure_dates:
            await self._reply_outcome(
                target,
                recipient,
                SearchOutcome(status="no_results"),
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

    async def handle_search_command(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        command: SlashCommand,
    ) -> None:
        """Handle setting/display slash commands without searching."""
        action = command.action
        if action in {"get_destination", "get_dates"}:
            if recipient.channel == TELEGRAM_CHANNEL:
                await self._start_telegram_setting_prompt(
                    target, recipient, action
                )
                return
            if recipient.channel == LINE_CHANNEL:
                await self._start_line_setting_prompt(
                    target, recipient, action
                )
                return
        if action in {"get_notify", "set_notify", "disable_notify"}:
            await self._handle_notify_action(target, recipient, command)
            return
        if action == "add_airlines":
            if recipient.channel == TELEGRAM_CHANNEL:
                await self._start_telegram_airline_add_prompt(target, recipient)
                return
            if recipient.channel == LINE_CHANNEL:
                await self._start_line_airline_add_prompt(target, recipient)
                return
        if action in {"get_airlines", "toggle_airlines", "reset_airlines"}:
            await self._handle_airlines_action(target, recipient, command)
            return
        try:
            today = self.now().date()
            if action == "help":
                message = self._welcome_message(recipient.channel)
            elif action == "reset":
                # Clear first so /reset also works when a config change made
                # the stored overrides invalid.
                self.store.clear_user_search_settings(recipient.key)
                self.store.clear_notify_setting(
                    recipient.key, today, self.now()
                )
                criteria = resolve_criteria(
                    self.settings,
                    UserSearchSettings(),
                    today=today,
                )
                message = (
                    "已重設個人設定。\n"
                    f"目的地：{criteria.destination}\n"
                    f"出發日期：{criteria.date_start.isoformat()}\n"
                    f"回程日期：{criteria.date_end.isoformat()}\n"
                    "每日推播：已關閉"
                )
            else:
                current_settings = self.store.get_user_search_settings(
                    recipient.key
                )
                if action == "get_destination":
                    criteria = self.effective_criteria(
                        recipient, today=today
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
                        recipient.key, candidate, self.now()
                    )
                    message = (
                        f"已將旅遊目的地設為 {criteria.destination}"
                        f"（{criteria.origin} ⇄ {criteria.destination}）。"
                    )
                elif action == "get_dates":
                    criteria = self.effective_criteria(
                        recipient, today=today
                    )
                    message = (
                        f"目前出發日期：{criteria.date_start.isoformat()}"
                        f"（回程日期：{criteria.date_end.isoformat()}）。"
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
                        recipient.key, candidate, self.now()
                    )
                    message = (
                        f"已將出發日期設為 {criteria.date_start.isoformat()}、"
                        f"回程日期設為 {criteria.date_end.isoformat()}。"
                    )
                else:
                    raise ValueError(
                        f"Unknown slash command action: {action}"
                    )
        except SearchValidationError as error:
            message = str(error)
        try:
            await self.transport.reply(target, (StatusMessage(message),))
        except TransportError:
            logger.warning("Search command reply failed.", exc_info=True)

    async def _handle_notify_action(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        command: SlashCommand,
    ) -> None:
        key = recipient.key
        current = self.now()
        today = current.date()
        if command.action == "get_notify":
            setting = self.store.get_notify_setting(key)
            if setting.enabled and setting.daily_time is not None:
                message = f"目前每日推播：開啟（每日 {setting.daily_time}）"
            else:
                message = "目前每日推播：關閉"
        elif command.action == "set_notify":
            if command.notify_time is None or not _is_notify_time(
                command.notify_time
            ):
                message = (
                    "時間格式需為 HH:MM（24 小時制，00:00～23:59）。"
                )
            else:
                time_value = command.notify_time
                start_date = (
                    today
                    if time_value > current.strftime("%H:%M")
                    else today + timedelta(days=1)
                )
                self.store.save_notify_setting(
                    key, time_value, start_date, current
                )
                message = f"已開啟每日推播：每日 {time_value}。"
        elif command.action == "disable_notify":
            self.store.disable_notify(key, current)
            message = "已關閉每日推播。"
        else:
            raise ValueError(f"Unknown notify action: {command.action}")
        try:
            await self.transport.reply(target, (StatusMessage(message),))
        except TransportError:
            logger.warning("Notify command reply failed.", exc_info=True)

    async def _handle_airlines_action(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        command: SlashCommand,
    ) -> None:
        key = recipient.key
        today = self.now().date()
        try:
            criteria = self.effective_criteria(recipient, today=today)
            if command.action == "get_airlines":
                await self._send_airlines_menu(target, recipient, criteria)
                return
            current_settings = self.store.get_user_search_settings(key)
            baseline = repair_user_settings(
                self.settings, current_settings, today=today
            )
            if command.action == "toggle_airlines":
                if command.airline_code is None:
                    raise ValueError("Missing airline code.")
                code = normalize_airline_code(command.airline_code)
                selected = set(criteria.airlines)
                if code in selected:
                    if len(selected) <= 1:
                        raise SearchValidationError(
                            AIRLINES_AT_LEAST_ONE_MESSAGE, field="airlines"
                        )
                    selected.remove(code)
                else:
                    selected.add(code)
                candidate = replace(
                    baseline,
                    airlines=normalize_airlines(tuple(selected)),
                )
                new_criteria = resolve_criteria(
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                await self._send_airlines_menu(
                    target, recipient, new_criteria
                )
            elif command.action == "reset_airlines":
                candidate = replace(baseline, airlines=None)
                new_criteria = resolve_criteria(
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                await self._send_airlines_menu(
                    target,
                    recipient,
                    new_criteria,
                    prefix="已將航空公司清單重設為預設。\n",
                )
            else:
                raise ValueError(
                    f"Unknown airlines action: {command.action}"
                )
        except SearchValidationError as error:
            try:
                await self.transport.reply(target, (StatusMessage(str(error)),))
            except TransportError:
                logger.warning("Airlines error reply failed.", exc_info=True)

    def _airlines_menu_message(
        self,
        channel: str,
        criteria: SearchCriteria,
        *,
        prefix: str = "",
    ) -> StatusMessage:
        current = tuple(sorted(criteria.airlines))
        selected = set(current)
        toggle_codes = tuple(
            sorted(set(self.settings.airlines) | selected)
        )
        body = (
            f"{prefix}目前航空公司：{'、'.join(current)}\n"
            "點選按鈕可將航空公司加入或移除（至少保留 1 家）。"
        )
        if channel == TELEGRAM_CHANNEL:
            return StatusMessage(
                body,
                reply_markup=_telegram_airline_keyboard(toggle_codes),
            )
        buttons = tuple(
            (
                (f"✅ {code}" if code in selected else f"⬜ {code}"),
                f"/airlines toggle {code}",
            )
            for code in toggle_codes
        ) + (("新增代碼", "/airlines add"), ("重設", "/airlines reset"))
        return StatusMessage(
            body,
            line_menu=LineMenu(
                title="航空公司設定",
                body=body,
                buttons=buttons,
            ),
        )

    async def _send_airlines_menu(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        criteria: SearchCriteria,
        *,
        prefix: str = "",
    ) -> bool:
        message = self._airlines_menu_message(
            recipient.channel, criteria, prefix=prefix
        )
        try:
            await self.transport.reply(target, (message,))
            return True
        except TransportError:
            logger.warning("Airlines menu reply failed.", exc_info=True)
            return False

    async def _start_telegram_airline_add_prompt(
        self,
        target: ReplyTarget,
        recipient: Recipient,
    ) -> None:
        key = recipient.key
        pending = _PendingTelegramSetting("airline_add")
        self._pending_telegram_settings[key] = pending
        delivered = await self._reply_telegram_status(
            target,
            AIRLINES_ADD_PROMPT,
            _force_reply_markup("2碼航空代碼，例如 CI"),
        )
        if (
            not delivered
            and self._pending_telegram_settings.get(key) is pending
        ):
            self._pending_telegram_settings.pop(key, None)

    async def _start_line_airline_add_prompt(
        self,
        target: ReplyTarget,
        recipient: Recipient,
    ) -> None:
        key = recipient.key
        pending = _PendingLineSetting("airline_add")
        self._pending_line_settings[key] = pending
        delivered = await self._reply_line_status(target, AIRLINES_ADD_PROMPT)
        if not delivered and self._pending_line_settings.get(key) is pending:
            self._pending_line_settings.pop(key, None)

    async def _reply_telegram_status(
        self,
        target: ReplyTarget,
        text: str,
        reply_markup: dict[str, object] | None = None,
    ) -> bool:
        try:
            await self.transport.reply(
                target, (StatusMessage(text, reply_markup=reply_markup),)
            )
            return True
        except TransportError:
            logger.warning("Telegram setting reply failed.", exc_info=True)
            return False

    async def _start_telegram_setting_prompt(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        action: str,
    ) -> None:
        key = recipient.key
        today = self.now().date()
        criteria = self.effective_criteria(recipient, today=today)
        if action == "get_destination":
            pending = _PendingTelegramSetting("destination")
            message = TELEGRAM_DESTINATION_PROMPT_TEMPLATE.format(
                destination=criteria.destination,
                origin=criteria.origin,
            )
            reply_markup = _force_reply_markup("3碼IATA，例如 KIX")
        elif action == "get_dates":
            pending = _PendingTelegramSetting("dates_start")
            message = TELEGRAM_DATES_START_PROMPT_TEMPLATE.format(
                date_start=criteria.date_start.isoformat(),
                date_end=criteria.date_end.isoformat(),
            )
            reply_markup = _telegram_calendar_keyboard(
                today, _calendar_month(today)
            )
        else:
            raise ValueError(f"Unknown Telegram setting action: {action}")
        # Set pending before awaiting so a concurrent reply in the same batch
        # sees it; if the prompt itself fails to send, drop it again.
        self._pending_telegram_settings[key] = pending
        delivered = await self._reply_telegram_status(
            target, message, reply_markup
        )
        if not delivered and self._pending_telegram_settings.get(key) is pending:
            self._pending_telegram_settings.pop(key, None)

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

    async def _edit_telegram_reply_markup(
        self,
        target: ReplyTarget,
        message_id: int,
        reply_markup: dict[str, object],
    ) -> None:
        transport = self._telegram_transport()
        edit = getattr(transport, "edit_message_reply_markup", None)
        if edit is None:
            return
        try:
            await edit(target.key, message_id, reply_markup)
        except TransportError:
            logger.warning(
                "Telegram calendar keyboard update failed.", exc_info=True
            )

    async def _handle_telegram_callback(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        event: InboundEvent,
    ) -> None:
        await self._answer_telegram_callback(event.callback_query_id)
        if event.callback_message_id is None:
            return
        key = recipient.key
        lock = self._telegram_callback_locks.setdefault(key, asyncio.Lock())
        async with lock:
            data = event.callback_data
            if data == _TELEGRAM_CALENDAR_NOOP:
                return
            pending = self._pending_telegram_settings.get(key)
            if pending is None or pending.action != "dates_start":
                return
            today = self.now().date()
            try:
                max_date = _add_calendar_months(
                    today, _TELEGRAM_CALENDAR_MAX_MONTHS
                )
            except OverflowError:
                return
            if data.startswith(_TELEGRAM_CALENDAR_NAV_PREFIX):
                target_month = _parse_calendar_month(data)
                if target_month is None:
                    return
                if not (
                    _calendar_month(today)
                    <= target_month
                    <= _calendar_month(max_date)
                ):
                    return
                await self._edit_telegram_reply_markup(
                    target,
                    event.callback_message_id,
                    _telegram_calendar_keyboard(today, target_month),
                )
                return
            if data.startswith(_TELEGRAM_CALENDAR_DAY_PREFIX):
                selected = _parse_calendar_day(data)
                if selected is None or selected < today or selected > max_date:
                    return
                next_pending = _PendingTelegramSetting(
                    "dates_end", date_start=selected
                )
                self._pending_telegram_settings[key] = next_pending
                await self._edit_telegram_reply_markup(
                    target,
                    event.callback_message_id,
                    {"inline_keyboard": []},
                )
                message = TELEGRAM_DATES_END_PROMPT_TEMPLATE.format(
                    date_start=selected.isoformat(),
                )
                delivered = await self._reply_telegram_status(
                    target, message, _telegram_date_keyboard(selected)
                )
                if (
                    not delivered
                    and self._pending_telegram_settings.get(key) is next_pending
                ):
                    self._pending_telegram_settings.pop(key, None)
                return

    async def _handle_pending_telegram_setting(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        pending: _PendingTelegramSetting,
        text: str,
    ) -> None:
        key = recipient.key
        today = self.now().date()
        reply_markup: dict[str, object] | None = None
        try:
            if pending.action == "destination":
                self._pending_telegram_settings.pop(key, None)
                current_settings = self.store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self.settings, current_settings, today=today
                )
                destination = normalize_destination(
                    text, origin=self.settings.origin
                )
                candidate = replace(baseline, destination=destination)
                criteria = resolve_criteria(
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                message = (
                    f"已將旅遊目的地設為 {criteria.destination}"
                    f"（{criteria.origin} ⇄ {criteria.destination}）。"
                )
            elif pending.action == "airline_add":
                self._pending_telegram_settings.pop(key, None)
                current_settings = self.store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self.settings, current_settings, today=today
                )
                code = normalize_airline_code(text)
                current_criteria = self.effective_criteria(
                    recipient, today=today
                )
                if code in current_criteria.airlines:
                    await self._send_airlines_menu(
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
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                await self._send_airlines_menu(
                    target,
                    recipient,
                    criteria,
                    prefix=f"已新增航空公司 {code}。\n",
                )
                return
            elif pending.action == "dates_start":
                start = parse_date_value(text, field="date_start")
                if start < today:
                    raise SearchValidationError(
                        "出發日不得早於今天。", field="date_start"
                    )
                next_pending = _PendingTelegramSetting(
                    "dates_end", date_start=start
                )
                self._pending_telegram_settings[key] = next_pending
                message = TELEGRAM_DATES_END_PROMPT_TEMPLATE.format(
                    date_start=start.isoformat(),
                )
                reply_markup = _telegram_date_keyboard(start)
                delivered = await self._reply_telegram_status(
                    target, message, reply_markup
                )
                if (
                    not delivered
                    and self._pending_telegram_settings.get(key) is next_pending
                ):
                    self._pending_telegram_settings.pop(key, None)
                return
            elif pending.action == "dates_end":
                self._pending_telegram_settings.pop(key, None)
                end = parse_date_value(text, field="date_end")
                if pending.date_start is None:
                    raise ValueError("Missing start date for pending dates.")
                current_settings = self.store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self.settings, current_settings, today=today
                )
                candidate = replace(
                    baseline,
                    date_start=pending.date_start,
                    date_end=end,
                )
                criteria = resolve_criteria(
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                message = (
                    f"已將出發日期設為 {criteria.date_start.isoformat()}、"
                    f"回程日期設為 {criteria.date_end.isoformat()}。"
                )
                reply_markup = _TELEGRAM_REMOVE_KEYBOARD
            else:
                raise ValueError(
                    f"Unknown pending Telegram setting: {pending.action}"
                )
        except SearchValidationError as error:
            self._pending_telegram_settings.pop(key, None)
            if pending.action in ("dates_start", "dates_end"):
                reply_markup = _TELEGRAM_REMOVE_KEYBOARD
            message = str(error)
        await self._reply_telegram_status(target, message, reply_markup)

    async def _reply_line_status(
        self,
        target: ReplyTarget,
        text: str,
        line_date_picker: LineDatePickerAction | None = None,
    ) -> bool:
        try:
            await self.transport.reply(
                target,
                (
                    StatusMessage(
                        text, line_date_picker=line_date_picker
                    ),
                ),
            )
            return True
        except TransportError:
            logger.warning("LINE setting reply failed.", exc_info=True)
            return False

    async def _start_line_setting_prompt(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        action: str,
    ) -> None:
        key = recipient.key
        today = self.now().date()
        criteria = self.effective_criteria(recipient, today=today)
        line_date_picker: LineDatePickerAction | None = None
        if action == "get_destination":
            pending = _PendingLineSetting("destination")
            message = TELEGRAM_DESTINATION_PROMPT_TEMPLATE.format(
                destination=criteria.destination,
                origin=criteria.origin,
            )
        elif action == "get_dates":
            pending = _PendingLineSetting("dates_start")
            message = TELEGRAM_DATES_START_PROMPT_TEMPLATE.format(
                date_start=criteria.date_start.isoformat(),
                date_end=criteria.date_end.isoformat(),
            )
            line_date_picker = LineDatePickerAction(
                label=_LINE_DATES_START_PICKER_LABEL,
                data=_LINE_DATES_START_PICKER_DATA,
                max_date=_LINE_INTERACTIVE_MAX_START_DATE,
            )
        else:
            raise ValueError(f"Unknown LINE setting action: {action}")
        self._pending_line_settings[key] = pending
        delivered = await self._reply_line_status(
            target, message, line_date_picker
        )
        if not delivered and self._pending_line_settings.get(key) is pending:
            self._pending_line_settings.pop(key, None)

    async def _handle_pending_line_setting(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        pending: _PendingLineSetting,
        *,
        text: str | None = None,
        postback_date: date | None = None,
    ) -> None:
        key = recipient.key
        today = self.now().date()
        try:
            if pending.action == "destination":
                self._pending_line_settings.pop(key, None)
                current_settings = self.store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self.settings, current_settings, today=today
                )
                destination = normalize_destination(
                    text or "", origin=self.settings.origin
                )
                candidate = replace(baseline, destination=destination)
                criteria = resolve_criteria(
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                message = (
                    f"已將旅遊目的地設為 {criteria.destination}"
                    f"（{criteria.origin} ⇄ {criteria.destination}）。"
                )
            elif pending.action == "airline_add":
                self._pending_line_settings.pop(key, None)
                current_settings = self.store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self.settings, current_settings, today=today
                )
                code = normalize_airline_code(text or "")
                current_criteria = self.effective_criteria(
                    recipient, today=today
                )
                if code in current_criteria.airlines:
                    await self._send_airlines_menu(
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
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                await self._send_airlines_menu(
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
                if not (
                    _LINE_INTERACTIVE_MIN_DATE
                    <= start
                    <= _LINE_INTERACTIVE_MAX_START_DATE
                ):
                    raise SearchValidationError(
                        "日期超出可選範圍。", field="date_start"
                    )
                if start < today:
                    raise SearchValidationError(
                        "出發日不得早於今天。", field="date_start"
                    )
                next_pending = _PendingLineSetting(
                    "dates_end", date_start=start
                )
                self._pending_line_settings[key] = next_pending
                message = TELEGRAM_DATES_END_PROMPT_TEMPLATE.format(
                    date_start=start.isoformat(),
                )
                line_date_picker = LineDatePickerAction(
                    label=_LINE_DATES_END_PICKER_LABEL,
                    data=_LINE_DATES_END_PICKER_DATA,
                    initial=start,
                    min_date=start,
                    max_date=_LINE_INTERACTIVE_MAX_END_DATE,
                )
                delivered = await self._reply_line_status(
                    target, message, line_date_picker
                )
                if (
                    not delivered
                    and self._pending_line_settings.get(key) is next_pending
                ):
                    self._pending_line_settings.pop(key, None)
                return
            elif pending.action == "dates_end":
                self._pending_line_settings.pop(key, None)
                end = (
                    postback_date
                    if postback_date is not None
                    else parse_date_value(text or "", field="date_end")
                )
                if not (
                    _LINE_INTERACTIVE_MIN_DATE
                    <= end
                    <= _LINE_INTERACTIVE_MAX_END_DATE
                ):
                    raise SearchValidationError(
                        "日期超出可選範圍。", field="date_end"
                    )
                if pending.date_start is None:
                    raise ValueError("Missing start date for pending dates.")
                current_settings = self.store.get_user_search_settings(key)
                baseline = repair_user_settings(
                    self.settings, current_settings, today=today
                )
                candidate = replace(
                    baseline,
                    date_start=pending.date_start,
                    date_end=end,
                )
                criteria = resolve_criteria(
                    self.settings, candidate, today=today
                )
                self.store.save_user_search_settings(
                    key, candidate, self.now()
                )
                message = (
                    f"已將出發日期設為 {criteria.date_start.isoformat()}、"
                    f"回程日期設為 {criteria.date_end.isoformat()}。"
                )
            else:
                raise ValueError(
                    f"Unknown pending LINE setting: {pending.action}"
                )
        except SearchValidationError as error:
            self._pending_line_settings.pop(key, None)
            message = str(error)
        await self._reply_line_status(target, message)

    async def _handle_line_postback(
        self,
        target: ReplyTarget,
        recipient: Recipient,
        event: InboundEvent,
    ) -> None:
        key = recipient.key
        pending = self._pending_line_settings.get(key)
        if pending is None or event.postback_date is None:
            return
        if (
            pending.action == "dates_start"
            and event.postback_data == _LINE_DATES_START_PICKER_DATA
        ) or (
            pending.action == "dates_end"
            and event.postback_data == _LINE_DATES_END_PICKER_DATA
        ):
            await self._handle_pending_line_setting(
                target,
                recipient,
                pending,
                postback_date=event.postback_date,
            )

    def _welcome_message(self, channel: str) -> str:
        template = (
            TELEGRAM_WELCOME_MESSAGE_TEMPLATE
            if channel == TELEGRAM_CHANNEL
            else WELCOME_MESSAGE_TEMPLATE
        )
        return template.format(
            origin=self.settings.origin,
            destination=self.settings.destination,
        )

    async def handle_follow(self, target: ReplyTarget) -> None:
        message = self._welcome_message(target.channel)
        try:
            await self.transport.reply(target, (StatusMessage(message),))
        except TransportError:
            logger.warning("Follow welcome reply failed.", exc_info=True)

    async def handle_inbound(self, event: InboundEvent) -> None:
        """Dispatch a normalized inbound event through the shared pipeline."""
        is_telegram = event.recipient.channel == TELEGRAM_CHANNEL
        is_line = event.recipient.channel == LINE_CHANNEL
        if event.kind == "unfollow":
            if is_line:
                self._pending_line_settings.pop(event.recipient.key, None)
            self.store.unregister_recipient(
                event.recipient.channel, event.recipient.user_id
            )
            return

        # Every accepted one-to-one event registers the sender for daily
        # pushes, even when the text/command itself is ignored.
        self.store.register_recipient(
            event.recipient.channel,
            event.recipient.user_id,
            self.now(),
        )

        if event.kind == "welcome":
            if is_telegram:
                self._pending_telegram_settings.pop(event.recipient.key, None)
            elif is_line:
                self._pending_line_settings.pop(event.recipient.key, None)
            if event.target is not None:
                await self.handle_follow(event.target)
            return
        if event.kind == "postback":
            if is_line and event.target is not None:
                try:
                    await self._handle_line_postback(
                        event.target, event.recipient, event
                    )
                except Exception:
                    logger.exception("Could not process LINE postback.")
            return
        if event.kind == "callback":
            if is_telegram and event.target is not None:
                try:
                    await self._handle_telegram_callback(
                        event.target, event.recipient, event
                    )
                except Exception:
                    logger.exception("Could not process Telegram callback.")
            return
        if event.target is None:
            return
        stripped = event.text.strip()
        if is_telegram and stripped:
            if stripped.startswith("/"):
                self._pending_telegram_settings.pop(event.recipient.key, None)
            else:
                pending = self._pending_telegram_settings.get(
                    event.recipient.key
                )
                if pending is not None:
                    try:
                        await self._handle_pending_telegram_setting(
                            event.target, event.recipient, pending, stripped
                        )
                    except Exception:
                        logger.exception(
                            "Could not process pending Telegram setting."
                        )
                    return
        if is_line and stripped:
            if stripped.startswith("/"):
                self._pending_line_settings.pop(event.recipient.key, None)
            else:
                pending = self._pending_line_settings.get(
                    event.recipient.key
                )
                if pending is not None:
                    try:
                        await self._handle_pending_line_setting(
                            event.target,
                            event.recipient,
                            pending,
                            text=stripped,
                        )
                    except Exception:
                        logger.exception(
                            "Could not process pending LINE setting."
                        )
                    return
        try:
            command = parse_slash_command(
                event.text, channel=event.recipient.channel
            )
            if command is None:
                return
            if command.action == "query":
                await self.handle_immediate_query(event.target, event.recipient)
                return
            await self.handle_search_command(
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
            return await self._deliver_claimed_users(
                claimed,
                local_date=local_date,
                hhmm=hhmm,
                current=current,
            )
        except asyncio.CancelledError:
            self._clear_claimed_rows(claimed, local_date)
            raise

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

    async def _deliver_claimed_users(
        self,
        claimed: tuple[str, ...],
        *,
        local_date: date,
        hhmm: str,
        current: datetime,
    ) -> RunResult:
        if not claimed:
            return RunResult(status="no_due_users")
        if not self.provider.configured:
            self._finish_states_for(claimed, local_date, "source_unconfigured")
            return RunResult(status="source_unconfigured")

        registered = set(self.store.list_recipients())
        groups: dict[
            tuple[object, ...],
            tuple[SearchCriteria, UserSearchSettings, list[Recipient]],
        ] = {}
        for key in claimed:
            recipient = self._recipient_from_key(key)
            setting = self.store.get_notify_setting(key)
            if (
                recipient is None
                or not self.transport.configured(recipient.channel)
                or not setting.enabled
                or setting.daily_time != hhmm
                or setting.start_date is None
                or setting.start_date > local_date
                or (recipient.channel, recipient.user_id) not in registered
            ):
                self.store.delete_daily_push_state_if_claimed(
                    key, local_date
                )
                continue
            overrides = self.store.get_user_search_settings(key)
            criteria = self._criteria_from_overrides(
                overrides, today=local_date, user_id=key
            )
            normalized = self.store.get_user_search_settings(key)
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
            group_label = (
                f"daily push {criteria.destination} "
                f"{criteria.date_start.isoformat()}..{criteria.date_end.isoformat()} "
                f"airlines={','.join(criteria.airlines)}"
            )
            try:
                outcome = await self.search(
                    manual=False,
                    criteria_factory=lambda today, overrides=overrides, members=members: (
                        self._criteria_from_overrides(
                            overrides, today=today, user_id=members[0].key
                        )
                    ),
                    enforce_rate_limit=False,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("%s search failed.", group_label)
                self._finish_states_for(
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
                self._finish_states_for(
                    [recipient.key for recipient in members],
                    local_date,
                    kind,
                )
                continue

            group_delivered = 0
            group_offers = 0
            any_messages = False
            for channel, channel_members in _group_by_channel(members).items():
                try:
                    messages = self.format_push_messages(channel, outcome)
                except Exception:
                    logger.exception(
                        "%s formatting failed for %s.", group_label, channel
                    )
                    failure_kinds.append("failed")
                    self._finish_states_for(
                        [recipient.key for recipient in channel_members],
                        local_date,
                        "failed",
                    )
                    continue
                if not messages:
                    logger.error(
                        "%s: no matching fare message fits the %s message limits.",
                        group_label,
                        channel,
                    )
                    failure_kinds.append("message_too_long")
                    self._finish_states_for(
                        [recipient.key for recipient in channel_members],
                        local_date,
                        "message_too_long",
                    )
                    continue
                any_messages = True
                group_offers += sum(
                    len(message.offers) for message in messages
                )
                for recipient in channel_members:
                    # Pre-push re-check: unfollow/reset/disable/time changes
                    # may happen while the provider search is in flight.
                    setting = self.store.get_notify_setting(recipient.key)
                    state = self.store.get_daily_push_state(
                        recipient.key, local_date
                    )
                    current_registered = self.store.is_recipient_registered(
                        recipient.channel, recipient.user_id
                    )
                    if not (
                        setting.enabled
                        and self.transport.configured(recipient.channel)
                        and setting.daily_time == hhmm
                        and setting.start_date is not None
                        and setting.start_date <= local_date
                        and current_registered
                        and state == "claimed"
                    ):
                        self.store.delete_daily_push_state_if_claimed(
                            recipient.key, local_date
                        )
                        continue
                    push_now = self.now()
                    if not self.store.update_daily_push_state(
                        recipient.key, local_date, "pushing", push_now
                    ):
                        continue
                    try:
                        pushed = await self._push_message_batches(
                            recipient,
                            messages,
                            context=(
                                f"{group_label} -> "
                                f"{_mask_user_id(recipient.key)}"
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
                    finish_now = self.now()
                    if pushed:
                        group_delivered += 1
                        delivered_users += 1
                        updated = self.store.update_daily_push_state(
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
                                self.store.record_daily_push_state(
                                    recipient.key,
                                    finish_date,
                                    "notified",
                                    finish_now,
                                )
                    else:
                        failed_users += 1
                        self.store.update_daily_push_state(
                            recipient.key,
                            local_date,
                            "delivery_error",
                            finish_now,
                        )
            if group_delivered == 0 and any_messages:
                failure_kinds.append("delivery_error")
            elif group_delivered > 0:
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

    def _finish_states_for(
        self,
        keys: list[str] | tuple[str, ...],
        local_date: date,
        status: str,
    ) -> None:
        now = self.now()
        for key in keys:
            self.store.update_daily_push_state(key, local_date, status, now)

    @staticmethod
    def _recipient_from_key(key: str) -> Recipient | None:
        channel, separator, user_id = key.partition(":")
        if not separator or not channel or not user_id:
            return None
        return Recipient(channel, user_id)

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

def _group_by_channel(
    recipients: list[Recipient],
) -> dict[str, list[Recipient]]:
    """Group recipients by channel so each channel composes/pushes its own."""
    by_channel: dict[str, list[Recipient]] = {}
    for recipient in recipients:
        by_channel.setdefault(recipient.channel, []).append(recipient)
    return by_channel


def _mask_user_id(user_id: str) -> str:
    if len(user_id) <= 6:
        return "***"
    return f"{user_id[:3]}...{user_id[-3:]}"


_NOTIFY_TIME_PATTERN = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def _is_notify_time(value: object) -> bool:
    return isinstance(value, str) and _NOTIFY_TIME_PATTERN.fullmatch(value) is not None
