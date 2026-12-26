from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .codes import AIRLINE_PATTERN as AIRLINE_CODE_PATTERN
from .codes import AIRPORT_PATTERN as AIRPORT_CODE_PATTERN

logger = logging.getLogger(__name__)


ROOT = Path(__file__).resolve().parent.parent
REMOVED_CONFIG_KEYS = (
    "destinations_file",
    "origin_airports",
    "default_trip_days",
    "exchange_rates_to_twd",
    "search_window_days",
    "monitors",
    "date_start",
    "date_end",
    "trip_days",
    "schedule",
    "daily_at",
)


class ConfigurationError(ValueError):
    """Raised when local configuration is missing or invalid."""


DEFAULT_RATE_LIMIT_MAX_QUERIES = 10
DEFAULT_RATE_LIMIT_WINDOW_MINUTES = 60
MIN_RATE_LIMIT_MAX_QUERIES = 1
MAX_RATE_LIMIT_MAX_QUERIES = 1000
MIN_RATE_LIMIT_WINDOW_MINUTES = 1
MAX_RATE_LIMIT_WINDOW_MINUTES = 1440


@dataclass(frozen=True)
class RateLimitSettings:
    max_queries: int = DEFAULT_RATE_LIMIT_MAX_QUERIES
    window_minutes: int = DEFAULT_RATE_LIMIT_WINDOW_MINUTES


@dataclass(frozen=True)
class Settings:
    root: Path
    timezone: ZoneInfo
    origin: str
    destination: str
    airlines: tuple[str, ...]
    daily_search_limit: int
    state_path: Path
    line_channel_secret: str
    line_channel_access_token: str
    telegram_bot_token: str
    query_token: str = ""
    # Public HTTPS origin used by LINE settings-page buttons. load_settings
    # requires PUBLIC_BASE_URL; the default only keeps direct Settings()
    # construction in unit tests convenient.
    public_base_url: str = "https://example.test"
    legacy_line_user_ids: tuple[str, ...] = ()
    legacy_telegram_chat_ids: tuple[str, ...] = ()
    rate_limit: RateLimitSettings = RateLimitSettings()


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
            + ". Remove them from config.json; the bot now searches a single "
            "round-trip date pair (departure date_start and return date_end) "
            "configured by origin, destination and airlines, with dynamic "
            "default dates computed from today, and daily push is configured "
            "per user on the settings web page."
        )

    root = path.parent
    try:
        timezone = ZoneInfo(raw.get("timezone", "Asia/Taipei"))
    except (ZoneInfoNotFoundError, TypeError) as error:
        raise ConfigurationError("timezone must be a valid IANA timezone.") from error

    origin = _airport_code(raw.get("origin"), "origin")
    destination = _airport_code(raw.get("destination"), "destination")
    if origin == destination:
        raise ConfigurationError(
            "'origin' and 'destination' must be different airports."
        )

    airlines = _airline_codes(raw.get("airlines"))
    daily_search_limit = _int_in_range(
        raw.get("daily_search_limit", 10),
        "daily_search_limit",
        minimum=1,
        maximum=1000,
    )
    rate_limit = _parse_rate_limit(raw.get("rate_limit", {}))
    # Legacy allowlists are only read once at startup to seed the SQLite
    # recipient registry; they never gate access to the bot anymore.
    legacy_line_user_ids = _legacy_line_user_ids(env)
    legacy_telegram_chat_ids = _split_user_ids(
        env.get("TELEGRAM_ALLOWED_CHAT_IDS", "")
    )
    public_base_url = _public_base_url(env.get("PUBLIC_BASE_URL", ""))

    state_value = raw.get("state_file", "data/travelbot.sqlite3")
    if not isinstance(state_value, str) or not state_value.strip():
        raise ConfigurationError("'state_file' must be a non-empty path.")
    state_path = Path(state_value)
    if not state_path.is_absolute():
        state_path = root / state_path

    return Settings(
        root=root,
        timezone=timezone,
        origin=origin,
        destination=destination,
        airlines=airlines,
        daily_search_limit=daily_search_limit,
        state_path=state_path,
        line_channel_secret=env.get("LINE_CHANNEL_SECRET", ""),
        line_channel_access_token=env.get("LINE_CHANNEL_ACCESS_TOKEN", ""),
        telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
        query_token=env.get("HTTP_QUERY_TOKEN", "").strip(),
        public_base_url=public_base_url,
        legacy_line_user_ids=legacy_line_user_ids,
        legacy_telegram_chat_ids=legacy_telegram_chat_ids,
        rate_limit=rate_limit,
    )


def _public_base_url(value: Any) -> str:
    """Validate the required PUBLIC_BASE_URL used by LINE settings links.

    Only a root-origin absolute https URL is accepted. The value is trimmed
    and has trailing slashes removed so callers can append route paths.
    """
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(
            "PUBLIC_BASE_URL must be set to a valid absolute https:// URL "
            "(for example https://your-public-domain.example)."
        )
    candidate = value.strip().rstrip("/")
    if not candidate or "\\" in candidate or any(
        ch.isspace() for ch in candidate
    ):
        raise ConfigurationError(
            "PUBLIC_BASE_URL must be a valid absolute https:// URL without "
            "a path, query, or fragment (for example "
            "https://your-public-domain.example)."
        )
    try:
        parts = urlsplit(candidate)
        port = parts.port
        hostname = parts.hostname
    except ValueError as error:
        raise ConfigurationError(
            "PUBLIC_BASE_URL must be a valid absolute https:// URL without "
            "a path, query, or fragment (for example "
            "https://your-public-domain.example)."
        ) from error
    if (
        parts.scheme.lower() != "https"
        or not parts.netloc
        or not hostname
        or parts.netloc.endswith(":")
        or (port is not None and not (1 <= port <= 65535))
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ConfigurationError(
            "PUBLIC_BASE_URL must be a valid absolute https:// URL without "
            "a path, query, or fragment (for example "
            "https://your-public-domain.example)."
        )
    return f"https://{parts.netloc}"


def _parse_rate_limit(value: Any) -> RateLimitSettings:
    if not isinstance(value, dict):
        raise ConfigurationError("'rate_limit' must be an object.")
    max_queries = _int_in_range(
        value.get("max_queries", DEFAULT_RATE_LIMIT_MAX_QUERIES),
        "rate_limit.max_queries",
        minimum=MIN_RATE_LIMIT_MAX_QUERIES,
        maximum=MAX_RATE_LIMIT_MAX_QUERIES,
    )
    window_minutes = _int_in_range(
        value.get("window_minutes", DEFAULT_RATE_LIMIT_WINDOW_MINUTES),
        "rate_limit.window_minutes",
        minimum=MIN_RATE_LIMIT_WINDOW_MINUTES,
        maximum=MAX_RATE_LIMIT_WINDOW_MINUTES,
    )
    return RateLimitSettings(
        max_queries=max_queries,
        window_minutes=window_minutes,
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


def _legacy_line_user_ids(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Resolve legacy LINE allowlist env values for one-time migration.

    The comma-separated variable wins when it has at least one non-empty
    value. Blank values mean "unset" so existing single-user .env files keep
    migrating their historical recipients.
    """
    explicit = _split_user_ids(environ.get("LINE_ALLOWED_USER_IDS", ""))
    if explicit:
        return explicit

    legacy_allowed = environ.get("LINE_ALLOWED_USER_ID", "").strip()
    legacy_user = environ.get("LINE_USER_ID", "").strip()
    if legacy_allowed and legacy_user and legacy_allowed != legacy_user:
        logger.warning(
            "LINE_ALLOWED_USER_ID and LINE_USER_ID differ; using "
            "LINE_ALLOWED_USER_ID for the one-time recipient import."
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
