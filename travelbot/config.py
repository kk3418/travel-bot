from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)


ROOT = Path(__file__).resolve().parent.parent
AIRLINE_CODE_PATTERN = re.compile(r"^[A-Z0-9]{2}$")
AIRPORT_CODE_PATTERN = re.compile(r"^[A-Z]{3}$")
MAX_DATE_RANGE_DAYS = 31
MIN_TRIP_DAYS = 2
MAX_TRIP_DAYS = 60
REMOVED_CONFIG_KEYS = (
    "destinations_file",
    "origin_airports",
    "default_trip_days",
    "exchange_rates_to_twd",
    "search_window_days",
    "monitors",
)


class ConfigurationError(ValueError):
    """Raised when local configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    root: Path
    timezone: ZoneInfo
    daily_at: time
    origin: str
    destination: str
    date_start: date
    date_end: date
    trip_days: int
    airlines: tuple[str, ...]
    daily_search_limit: int
    state_path: Path
    line_channel_secret: str
    line_channel_access_token: str
    line_allowed_user_ids: tuple[str, ...]
    query_token: str = ""


def load_dotenv(path: Path | None = None) -> None:
    """Load KEY=VALUE pairs without replacing variables already in the environment."""
    env_path = path or ROOT / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def load_settings(
    config_path: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    env = environ if environ is not None else os.environ
    path = Path(
        config_path or env.get("TRAVEL_BOT_CONFIG", ROOT / "config.json")
    )
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.is_file():
        raise ConfigurationError(
            f"Configuration file not found: {path}. "
            "Copy config.example.json to config.json and edit it first."
        )
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigurationError(f"Unable to read config file: {error}") from error
    if not isinstance(raw, dict):
        raise ConfigurationError("The root of config.json must be an object.")

    removed_keys = [key for key in REMOVED_CONFIG_KEYS if key in raw]
    if removed_keys:
        raise ConfigurationError(
            "Config keys no longer supported: "
            + ", ".join(f"'{key}'" for key in removed_keys)
            + ". Remove them from config.json; the bot now searches a single route "
            "configured by origin, destination, date_start, date_end, trip_days "
            "and airlines."
        )

    root = path.parent
    try:
        timezone = ZoneInfo(raw.get("timezone", "Asia/Taipei"))
    except (ZoneInfoNotFoundError, TypeError) as error:
        raise ConfigurationError("timezone must be a valid IANA timezone.") from error

    schedule = raw.get("schedule", {})
    if not isinstance(schedule, dict):
        raise ConfigurationError("'schedule' must be an object.")
    daily_at = _parse_time(schedule.get("daily_at", "09:00"))

    origin = _airport_code(raw.get("origin"), "origin")
    destination = _airport_code(raw.get("destination"), "destination")
    if origin == destination:
        raise ConfigurationError(
            "'origin' and 'destination' must be different airports."
        )

    date_start = _date(raw.get("date_start"), "date_start")
    date_end = _date(raw.get("date_end"), "date_end")
    if date_start > date_end:
        raise ConfigurationError("'date_start' must not be after 'date_end'.")
    if (date_end - date_start).days + 1 > MAX_DATE_RANGE_DAYS:
        raise ConfigurationError(
            f"date range must be at most {MAX_DATE_RANGE_DAYS} days (inclusive)."
        )

    trip_days = _int_in_range(
        raw.get("trip_days"),
        "trip_days",
        minimum=MIN_TRIP_DAYS,
        maximum=MAX_TRIP_DAYS,
    )
    airlines = _airline_codes(raw.get("airlines"))
    daily_search_limit = _int_in_range(
        raw.get("daily_search_limit", 10),
        "daily_search_limit",
        minimum=1,
        maximum=1000,
    )
    line_allowed_user_ids = _line_allowed_user_ids(env)

    state_value = raw.get("state_file", "data/travelbot.sqlite3")
    if not isinstance(state_value, str) or not state_value.strip():
        raise ConfigurationError("'state_file' must be a non-empty path.")
    state_path = Path(state_value)
    if not state_path.is_absolute():
        state_path = root / state_path

    return Settings(
        root=root,
        timezone=timezone,
        daily_at=daily_at,
        origin=origin,
        destination=destination,
        date_start=date_start,
        date_end=date_end,
        trip_days=trip_days,
        airlines=airlines,
        daily_search_limit=daily_search_limit,
        state_path=state_path,
        line_channel_secret=env.get("LINE_CHANNEL_SECRET", ""),
        line_channel_access_token=env.get("LINE_CHANNEL_ACCESS_TOKEN", ""),
        line_allowed_user_ids=line_allowed_user_ids,
        query_token=env.get("HTTP_QUERY_TOKEN", "").strip(),
    )


def _airport_code(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ConfigurationError(f"'{field}' must be a 3-letter IATA airport code.")
    code = value.strip().upper()
    if not AIRPORT_CODE_PATTERN.fullmatch(code):
        raise ConfigurationError(f"'{field}' must be a 3-letter IATA airport code.")
    return code


def _airline_codes(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigurationError(
            "'airlines' must be a non-empty list of 2-character IATA airline codes."
        )
    codes: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ConfigurationError(
                "'airlines' must be a non-empty list of 2-character IATA airline codes."
            )
        code = item.strip().upper()
        if not AIRLINE_CODE_PATTERN.fullmatch(code):
            raise ConfigurationError(
                "'airlines' must contain only 2-character IATA airline codes "
                "(letters or digits)."
            )
        if code not in codes:
            codes.append(code)
    return tuple(codes)


def _date(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise ConfigurationError(f"'{field}' must use YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ConfigurationError(f"'{field}' must use YYYY-MM-DD.") from error


def _int_in_range(value: Any, field: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigurationError(
            f"'{field}' must be an integer between {minimum} and {maximum}."
        )
    if value < minimum or value > maximum:
        raise ConfigurationError(
            f"'{field}' must be an integer between {minimum} and {maximum}."
        )
    return value


def _parse_time(value: Any) -> time:
    if not isinstance(value, str):
        raise ConfigurationError("'schedule.daily_at' must use HH:MM.")
    try:
        parsed = time.fromisoformat(value)
    except ValueError as error:
        raise ConfigurationError("'schedule.daily_at' must use HH:MM.") from error
    if parsed.second or parsed.microsecond or parsed.tzinfo is not None:
        raise ConfigurationError("'schedule.daily_at' must use HH:MM.")
    return parsed


def _line_allowed_user_ids(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Resolve the shared allowlist used for commands and daily pushes.

    The new comma-separated variable wins when it has at least one non-empty
    value. Blank values mean "unset" so existing single-user .env files keep
    working during migration.
    """
    explicit = _split_user_ids(environ.get("LINE_ALLOWED_USER_IDS", ""))
    if explicit:
        return explicit

    legacy_allowed = environ.get("LINE_ALLOWED_USER_ID", "").strip()
    legacy_user = environ.get("LINE_USER_ID", "").strip()
    if legacy_allowed and legacy_user and legacy_allowed != legacy_user:
        logger.warning(
            "LINE_ALLOWED_USER_ID and LINE_USER_ID differ; using "
            "LINE_ALLOWED_USER_ID. Set LINE_ALLOWED_USER_IDS to make the "
            "allowlist explicit."
        )
    if legacy_allowed:
        return _split_user_ids(legacy_allowed)
    if legacy_user:
        return _split_user_ids(legacy_user)
    return ()


def _split_user_ids(value: str) -> tuple[str, ...]:
    user_ids: list[str] = []
    for item in value.split(","):
        candidate = item.strip()
        if candidate and candidate not in user_ids:
            user_ids.append(candidate)
    return tuple(user_ids)
