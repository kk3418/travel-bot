from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

from .config import (
    MAX_DATE_RANGE_DAYS,
    MAX_TRIP_DAYS,
    MIN_TRIP_DAYS,
    Settings,
)
from .models import SearchCriteria, UserSearchSettings

DEFAULT_SEARCH_RANGE_DAYS = MAX_DATE_RANGE_DAYS
_AIRPORT_PATTERN = re.compile(r"^[A-Z]{3}$")
_DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class SearchValidationError(ValueError):
    """A user/API-supplied search condition is invalid."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


def add_one_calendar_month(value: date) -> date:
    """Add one calendar month, clamping the day to the target month's end."""
    month_index = value.month  # 1-based; adding one yields 2..13
    year = value.year + (month_index // 12)
    month = (month_index % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last_day))


def default_date_range(today: date) -> tuple[date, date]:
    """Default travel window: today+1 month through +13 days (14 inclusive)."""
    start = add_one_calendar_month(today)
    end = start + timedelta(days=DEFAULT_SEARCH_RANGE_DAYS - 1)
    return start, end


def normalize_destination(value: str, *, origin: str) -> str:
    if not isinstance(value, str):
        raise SearchValidationError(
            "目的地需為 3 碼 IATA 機場代碼。", field="destination"
        )
    code = value.strip().upper()
    if not _AIRPORT_PATTERN.fullmatch(code):
        raise SearchValidationError(
            "目的地需為 3 碼 IATA 機場代碼。", field="destination"
        )
    if code == origin:
        raise SearchValidationError(
            f"目的地不得與出發地相同（{origin}）。", field="destination"
        )
    return code


def parse_trip_days_value(value: str, *, field: str = "trip_days") -> int:
    if not isinstance(value, str):
        raise SearchValidationError(
            f"旅遊天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數。",
            field=field,
        )
    raw = value.strip()
    if not raw or not raw.isascii() or not raw.isdigit():
        raise SearchValidationError(
            f"旅遊天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數。",
            field=field,
        )
    digits = raw.lstrip("0") or "0"
    if len(digits) > len(str(MAX_TRIP_DAYS)):
        raise SearchValidationError(
            f"旅遊天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數。",
            field=field,
        )
    parsed = int(digits)
    if parsed < MIN_TRIP_DAYS or parsed > MAX_TRIP_DAYS:
        raise SearchValidationError(
            f"旅遊天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數。",
            field=field,
        )
    return parsed


def parse_date_value(value: str, *, field: str) -> date:
    if not isinstance(value, str):
        raise SearchValidationError(
            "日期格式需為 YYYY-MM-DD。", field=field
        )
    raw = value.strip()
    if not _DATE_PATTERN.fullmatch(raw):
        raise SearchValidationError(
            "日期格式需為 YYYY-MM-DD。", field=field
        )
    try:
        return date.fromisoformat(raw)
    except ValueError as error:
        raise SearchValidationError(
            "日期格式需為 YYYY-MM-DD。", field=field
        ) from error


def validate_criteria(criteria: SearchCriteria) -> None:
    if not isinstance(criteria.origin, str) or not _AIRPORT_PATTERN.fullmatch(
        criteria.origin
    ):
        raise SearchValidationError(
            "出發地需為 3 碼 IATA 機場代碼。", field="origin"
        )
    if not isinstance(criteria.destination, str) or not _AIRPORT_PATTERN.fullmatch(
        criteria.destination
    ):
        raise SearchValidationError(
            "目的地需為 3 碼 IATA 機場代碼。", field="destination"
        )
    if criteria.destination == criteria.origin:
        raise SearchValidationError(
            f"目的地不得與出發地相同（{criteria.origin}）。", field="destination"
        )
    if criteria.date_start > criteria.date_end:
        raise SearchValidationError(
            "搜索日期開始日不得晚於結束日。", field="date_start"
        )
    search_days = criteria.search_days
    if search_days > MAX_DATE_RANGE_DAYS:
        raise SearchValidationError(
            f"搜索日期範圍（含頭尾）不得超過 {MAX_DATE_RANGE_DAYS} 天。",
            field="date_end",
        )
    if (
        isinstance(criteria.trip_days, bool)
        or not isinstance(criteria.trip_days, int)
        or criteria.trip_days < MIN_TRIP_DAYS
        or criteria.trip_days > MAX_TRIP_DAYS
    ):
        raise SearchValidationError(
            f"旅遊天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數。",
            field="trip_days",
        )
    if criteria.trip_days > search_days:
        raise SearchValidationError(
            f"旅遊天數（{criteria.trip_days} 天）不得大於搜索天數（{search_days} 天）。",
            field="trip_days",
        )


def resolve_criteria(
    settings: Settings,
    overrides: UserSearchSettings,
    *,
    today: date,
) -> SearchCriteria:
    destination = overrides.destination or settings.destination
    trip_days = (
        settings.trip_days if overrides.trip_days is None else overrides.trip_days
    )
    if overrides.date_start is not None and overrides.date_end is not None:
        date_start, date_end = overrides.date_start, overrides.date_end
    else:
        date_start, date_end = default_date_range(today)
    criteria = SearchCriteria(
        origin=settings.origin,
        destination=destination,
        date_start=date_start,
        date_end=date_end,
        trip_days=trip_days,
    )
    validate_criteria(criteria)
    return criteria


def default_criteria(settings: Settings, *, today: date) -> SearchCriteria:
    return resolve_criteria(settings, UserSearchSettings(), today=today)
