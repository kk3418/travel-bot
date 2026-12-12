from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ROOT = Path(__file__).resolve().parent.parent


class ConfigurationError(ValueError):
    """Raised when local configuration is missing or invalid."""


@dataclass(frozen=True)
class Destination:
    id: str
    name: str
    region: str
    airports: tuple[str, ...]


@dataclass(frozen=True)
class ExchangeRate:
    twd_per_unit: Decimal
    as_of: date


@dataclass(frozen=True)
class Settings:
    root: Path
    timezone: ZoneInfo
    daily_at: time
    search_days: int
    default_trip_days: int
    origin_airports: tuple[str, ...]
    destinations: dict[str, Destination]
    exchange_rates_to_twd: dict[str, ExchangeRate]
    state_path: Path
    line_channel_secret: str
    line_channel_access_token: str
    line_user_id: str
    line_allowed_user_id: str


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
    path = Path(config_path or env.get("TRAVEL_BOT_CONFIG", ROOT / "config.json"))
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

    root = path.parent
    destinations_file = raw.get("destinations_file", "data/destinations.json")
    if not isinstance(destinations_file, str) or not destinations_file:
        raise ConfigurationError("'destinations_file' must be a non-empty path.")
    destinations_path = root / destinations_file
    try:
        destination_data = json.loads(destinations_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigurationError(f"Unable to read destinations file: {error}") from error

    destinations = _parse_destinations(destination_data)
    rates = _parse_exchange_rates(raw.get("exchange_rates_to_twd", {}))
    rates.setdefault("TWD", ExchangeRate(Decimal("1"), date.today()))

    removed_keys = [key for key in ("monitors", "search_window_days") if key in raw]
    if removed_keys:
        raise ConfigurationError(
            "Config keys no longer supported: "
            + ", ".join(f"'{key}'" for key in removed_keys)
            + ". Remove them from config.json; the search window is now set by the "
            "TRAVEL_BOT_SEARCH_DAYS environment variable (days from the window's "
            "start date)."
        )

    try:
        timezone = ZoneInfo(raw.get("timezone", "Asia/Taipei"))
    except (ZoneInfoNotFoundError, TypeError) as error:
        raise ConfigurationError("timezone must be a valid IANA timezone.") from error

    schedule = raw.get("schedule", {})
    if not isinstance(schedule, dict):
        raise ConfigurationError("'schedule' must be an object.")
    daily_at = _parse_time(schedule.get("daily_at", "09:00"))
    search_days = _bounded_int(
        env.get("TRAVEL_BOT_SEARCH_DAYS", "90"),
        "TRAVEL_BOT_SEARCH_DAYS",
        maximum=366,
    )
    default_trip_days = _positive_int(
        raw.get("default_trip_days", 5), "default_trip_days"
    )
    if default_trip_days > 60:
        raise ConfigurationError("default_trip_days must not exceed 60.")

    origins = _airport_codes(raw.get("origin_airports", ["TPE", "TSA"]), "origin_airports")
    state_path = Path(raw.get("state_file", "data/travelbot.sqlite3"))
    if not state_path.is_absolute():
        state_path = root / state_path

    return Settings(
        root=root,
        timezone=timezone,
        daily_at=daily_at,
        search_days=search_days,
        default_trip_days=default_trip_days,
        origin_airports=origins,
        destinations=destinations,
        exchange_rates_to_twd=rates,
        state_path=state_path,
        line_channel_secret=env.get("LINE_CHANNEL_SECRET", ""),
        line_channel_access_token=env.get("LINE_CHANNEL_ACCESS_TOKEN", ""),
        line_user_id=env.get("LINE_USER_ID", ""),
        line_allowed_user_id=env.get("LINE_ALLOWED_USER_ID", ""),
    )


def _parse_destinations(value: Any) -> dict[str, Destination]:
    if not isinstance(value, list) or not value:
        raise ConfigurationError(
            "The destinations file must contain a non-empty list."
        )
    parsed: dict[str, Destination] = {}
    airport_owner: dict[str, str] = {}
    for item in value:
        if not isinstance(item, dict):
            raise ConfigurationError("Each destination must be an object.")
        destination_id = item.get("id")
        name = item.get("name")
        region = item.get("region", "")
        airports = _airport_codes(item.get("airports"), f"{destination_id}.airports")
        if not isinstance(destination_id, str) or not destination_id.strip():
            raise ConfigurationError("Each destination needs a non-empty id.")
        if not isinstance(name, str) or not name.strip():
            raise ConfigurationError(f"Destination '{destination_id}' needs a name.")
        if destination_id in parsed:
            raise ConfigurationError(f"Duplicate destination id: {destination_id}")
        if not isinstance(region, str):
            raise ConfigurationError(f"Destination '{destination_id}' has invalid region.")
        for airport in airports:
            owner = airport_owner.get(airport)
            if owner is not None:
                raise ConfigurationError(
                    f"Airport {airport} is listed under both '{owner}' and "
                    f"'{destination_id}'; each airport may belong to one "
                    "destination only."
                )
            airport_owner[airport] = destination_id
        parsed[destination_id] = Destination(
            id=destination_id,
            name=name,
            region=region,
            airports=airports,
        )
    return parsed


def _parse_exchange_rates(value: Any) -> dict[str, ExchangeRate]:
    if not isinstance(value, dict):
        raise ConfigurationError("'exchange_rates_to_twd' must be an object.")
    rates: dict[str, ExchangeRate] = {}
    for currency, data in value.items():
        if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
            raise ConfigurationError(f"Invalid currency code: {currency!r}")
        if not isinstance(data, dict):
            raise ConfigurationError(
                f"Exchange rate {currency} must contain twd_per_unit and as_of."
            )
        try:
            rate = Decimal(str(data["twd_per_unit"]))
            as_of = date.fromisoformat(data["as_of"])
        except (KeyError, InvalidOperation, TypeError, ValueError) as error:
            raise ConfigurationError(f"Invalid exchange rate for {currency}.") from error
        if not rate.is_finite() or rate <= 0:
            raise ConfigurationError(f"Exchange rate for {currency} must be positive.")
        rates[currency.upper()] = ExchangeRate(rate, as_of)
    return rates


def _airport_codes(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigurationError(f"'{field}' must be a non-empty list of IATA codes.")
    codes: list[str] = []
    for code in value:
        if not isinstance(code, str) or len(code) != 3 or not code.isalpha():
            raise ConfigurationError(f"'{field}' contains an invalid IATA code: {code!r}")
        normalized = code.upper()
        if normalized not in codes:
            codes.append(normalized)
    return tuple(codes)


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"'{field}' must be a positive integer.")
    return value


def _bounded_int(value: Any, field: str, *, maximum: int) -> int:
    """Parse a positive-integer environment variable with an upper bound."""
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            parsed = int(str(value))
        except (TypeError, ValueError) as error:
            raise ConfigurationError(f"'{field}' must be an integer.") from error
    else:
        parsed = value
    if parsed <= 0 or parsed > maximum:
        raise ConfigurationError(
            f"'{field}' must be an integer between 1 and {maximum}."
        )
    return parsed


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
