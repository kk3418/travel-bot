from __future__ import annotations

from datetime import date, timedelta

from .codes import (
    AIRLINE_PATTERN as _AIRLINE_PATTERN,
    AIRPORT_PATTERN as _AIRPORT_PATTERN,
    DATE_PATTERN as _DATE_PATTERN,
)
from .config import Settings
from .models import SearchCriteria, UserSearchSettings
from .sources import (
    DEFAULT_SOURCE,
    SOURCE_ERROR,
    SUPPORTED_SOURCES,
    normalize_source as _normalize_source_value,
)

DEFAULT_RETURN_OFFSET_DAYS = 7
MAX_STOPS_VALUES = (0, 1, 2)
MAX_STOPS_ERROR = "轉機次數上限需為 0、1、2 或不限。"
PUSH_RESULT_LIMIT_VALUES = (5, 10, 15, 20, 25)
DEFAULT_PUSH_RESULT_LIMIT = 5
PUSH_RESULT_LIMIT_ERROR = "回傳筆數需為 5、10、15、20 或 25。"


class SearchValidationError(ValueError):
    """A user/API-supplied search condition is invalid."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


def default_date_range(today: date) -> tuple[date, date]:
    """Default trip: depart tomorrow, return seven days later (8 days inclusive)."""
    start = today + timedelta(days=1)
    end = start + timedelta(days=DEFAULT_RETURN_OFFSET_DAYS)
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


def normalize_airline_code(value: str, *, field: str = "airlines") -> str:
    if not isinstance(value, str):
        raise SearchValidationError(
            "航空公司代碼需為 2 碼英數。", field=field
        )
    code = value.strip().upper()
    if not _AIRLINE_PATTERN.fullmatch(code):
        raise SearchValidationError(
            "航空公司代碼需為 2 碼英數。", field=field
        )
    return code


def normalize_airlines(
    values: tuple[str, ...] | list[str], *, field: str = "airlines"
) -> tuple[str, ...]:
    """Validate, upper-case, dedupe and canonically sort an airline list."""
    if not isinstance(values, (tuple, list)):
        raise SearchValidationError(
            "航空公司清單需為至少 1 家的 2 碼英數代碼。", field=field
        )
    codes: set[str] = set()
    for value in values:
        codes.add(normalize_airline_code(value, field=field))
    if not codes:
        raise SearchValidationError(
            "航空公司清單至少需包含 1 家航空公司。", field=field
        )
    return tuple(sorted(codes))


def parse_airlines_value(value: str, *, field: str = "airlines") -> tuple[str, ...]:
    """Parse the comma-separated API airline list."""
    if not isinstance(value, str):
        raise SearchValidationError(
            "航空公司代碼需為 2 碼英數。", field=field
        )
    raw = value.strip()
    if not raw:
        raise SearchValidationError(
            "航空公司清單至少需包含 1 家航空公司。", field=field
        )
    codes: list[str] = []
    for part in raw.split(","):
        if not part.strip():
            raise SearchValidationError(
                "航空公司代碼需為 2 碼英數。", field=field
            )
        codes.append(normalize_airline_code(part, field=field))
    return normalize_airlines(tuple(codes), field=field)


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


def normalize_push_result_limit(
    value: object, *, field: str = "result_limit"
) -> int:
    """Validate a per-user daily-push result limit (5/10/15/20/25)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value not in PUSH_RESULT_LIMIT_VALUES
    ):
        raise SearchValidationError(PUSH_RESULT_LIMIT_ERROR, field=field)
    return value


def normalize_max_stops(value: object, *, field: str = "max_stops") -> int | None:
    """Validate a structured max_stops value (JSON API/settings)."""
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value not in MAX_STOPS_VALUES
    ):
        raise SearchValidationError(MAX_STOPS_ERROR, field=field)
    return value


def normalize_source(value: object, *, field: str = "source") -> str:
    """Validate and canonicalize a source id ("google" / "skyscanner")."""
    try:
        return _normalize_source_value(value)
    except ValueError as error:
        raise SearchValidationError(SOURCE_ERROR, field=field) from error


def parse_max_stops_value(value: object, *, field: str = "max_stops") -> int | None:
    """Parse the optional HTTP query-string max_stops value.

    Missing/blank means unrestricted; only the exact strings "0", "1", "2"
    are accepted.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise SearchValidationError(MAX_STOPS_ERROR, field=field)
    raw = value.strip()
    if not raw:
        return None
    if raw in ("0", "1", "2"):
        return int(raw)
    raise SearchValidationError(MAX_STOPS_ERROR, field=field)


def validate_criteria(
    criteria: SearchCriteria, *, today: date | None = None
) -> None:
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
    if not isinstance(criteria.date_start, date) or not isinstance(
        criteria.date_end, date
    ):
        raise SearchValidationError(
            "日期格式需為 YYYY-MM-DD。", field="date_start"
        )
    if criteria.date_start > criteria.date_end:
        raise SearchValidationError(
            "出發日不得晚於回程日。", field="date_start"
        )
    if today is not None and criteria.date_start < today:
        raise SearchValidationError(
            "出發日不得早於今天。", field="date_start"
        )
    airlines = criteria.airlines
    if not isinstance(airlines, (tuple, list)):
        raise SearchValidationError(
            "航空公司清單格式錯誤。", field="airlines"
        )
    for code in airlines:
        if not isinstance(code, str) or not _AIRLINE_PATTERN.fullmatch(code):
            raise SearchValidationError(
                "航空公司代碼需為 2 碼英數。", field="airlines"
            )
    normalize_max_stops(criteria.max_stops)
    if (
        not isinstance(criteria.source, str)
        or criteria.source not in SUPPORTED_SOURCES
    ):
        raise SearchValidationError(SOURCE_ERROR, field="source")


def shift_expired_date_range(
    date_start: date, date_end: date, *, today: date
) -> tuple[date | None, date | None]:
    """Shift an expired stored range to start tomorrow, keeping its length.

    Returns ``(None, None)`` when the shifted range cannot be represented
    (e.g. it would overflow ``date.max``); callers then fall back to defaults.
    """
    days = (date_end - date_start).days + 1
    if days <= 0:
        return None, None
    new_start = today + timedelta(days=1)
    try:
        new_end = new_start + timedelta(days=days - 1)
    except (OverflowError, ValueError):
        return None, None
    if new_end > date.max or new_end < new_start:
        return None, None
    return new_start, new_end


def normalize_stored_overrides(
    overrides: UserSearchSettings, *, today: date
) -> tuple[UserSearchSettings, bool]:
    """Normalize stored overrides: shift expired dates and validate airlines.

    Returns the normalized overrides and whether they changed (the caller
    persists the change when it has a store available).
    """
    changed = False
    date_start, date_end = overrides.date_start, overrides.date_end
    if (date_start is None) != (date_end is None):
        date_start = date_end = None
        changed = True
    elif date_start is not None and date_end is not None:
        if date_start > date_end:
            date_start = date_end = None
            changed = True
        elif date_start < today:
            date_start, date_end = shift_expired_date_range(
                date_start, date_end, today=today
            )
            changed = True
    airlines = overrides.airlines
    if airlines is not None:
        try:
            normalized_airlines = normalize_airlines(airlines)
        except SearchValidationError:
            normalized_airlines = None
        if normalized_airlines != tuple(airlines):
            changed = True
        airlines = normalized_airlines
    max_stops = overrides.max_stops
    try:
        normalized_max_stops = normalize_max_stops(max_stops)
    except SearchValidationError:
        normalized_max_stops = None
    if normalized_max_stops != max_stops:
        changed = True
    max_stops = normalized_max_stops
    source = overrides.source
    normalized_source: str | None
    if source is None:
        normalized_source = None
    else:
        try:
            normalized_source = normalize_source(source)
        except SearchValidationError:
            normalized_source = None
        if normalized_source != source:
            changed = True
    source = normalized_source
    if (
        date_start != overrides.date_start
        or date_end != overrides.date_end
        or airlines != overrides.airlines
        or max_stops != overrides.max_stops
        or source != overrides.source
    ):
        changed = True
    return (
        UserSearchSettings(
            destination=overrides.destination,
            date_start=date_start,
            date_end=date_end,
            airlines=airlines,
            max_stops=max_stops,
            source=source,
        ),
        changed,
    )


def resolve_criteria(
    settings: Settings,
    overrides: UserSearchSettings,
    *,
    today: date,
) -> SearchCriteria:
    destination = (
        normalize_destination(overrides.destination, origin=settings.origin)
        if overrides.destination is not None
        else settings.destination
    )
    date_start, date_end = overrides.date_start, overrides.date_end
    if date_start is None or date_end is None:
        date_start, date_end = default_date_range(today)
    airlines = (
        normalize_airlines(overrides.airlines)
        if overrides.airlines is not None
        else ()
    )
    max_stops = normalize_max_stops(overrides.max_stops)
    source = (
        normalize_source(overrides.source)
        if overrides.source is not None
        else DEFAULT_SOURCE
    )
    criteria = SearchCriteria(
        origin=settings.origin,
        destination=destination,
        date_start=date_start,
        date_end=date_end,
        airlines=airlines,
        max_stops=max_stops,
        source=source,
    )
    validate_criteria(criteria, today=today)
    return criteria


def default_criteria(settings: Settings, *, today: date) -> SearchCriteria:
    return resolve_criteria(settings, UserSearchSettings(), today=today)


def recover_effective_criteria(
    settings: Settings, overrides: UserSearchSettings, *, today: date
) -> SearchCriteria:
    """Recover a valid criteria from stored overrides after config/date changes.

    - an invalid destination equal to the current origin falls back to config;
    - an invalid or expired date range falls back to the dynamic default;
    - an invalid airline override falls back to unrestricted (empty tuple);
    - an expired, structurally valid date range is shifted forward preserving
      its inclusive length (see ADD-A2), or falls back to defaults if it
      cannot be represented.
    """
    destination = overrides.destination
    if destination is not None:
        try:
            destination = normalize_destination(
                destination, origin=settings.origin
            )
        except SearchValidationError:
            destination = None

    date_start, date_end = overrides.date_start, overrides.date_end
    if date_start is None or date_end is None or date_start > date_end:
        date_start, date_end = default_date_range(today)
    elif date_start < today:
        shifted_start, shifted_end = shift_expired_date_range(
            date_start, date_end, today=today
        )
        if shifted_start is None or shifted_end is None:
            date_start, date_end = default_date_range(today)
        else:
            date_start, date_end = shifted_start, shifted_end

    airlines = overrides.airlines
    if airlines is None:
        normalized_airlines: tuple[str, ...] = ()
    else:
        try:
            normalized_airlines = normalize_airlines(airlines)
        except SearchValidationError:
            normalized_airlines = ()

    try:
        normalized_max_stops = normalize_max_stops(overrides.max_stops)
    except SearchValidationError:
        normalized_max_stops = None
    try:
        normalized_source = (
            normalize_source(overrides.source)
            if overrides.source is not None
            else DEFAULT_SOURCE
        )
    except SearchValidationError:
        normalized_source = DEFAULT_SOURCE
    criteria = SearchCriteria(
        origin=settings.origin,
        destination=destination or settings.destination,
        date_start=date_start,
        date_end=date_end,
        airlines=normalized_airlines,
        max_stops=normalized_max_stops,
        source=normalized_source,
    )
    try:
        validate_criteria(criteria, today=today)
    except SearchValidationError:
        return default_criteria(settings, today=today)
    return criteria
