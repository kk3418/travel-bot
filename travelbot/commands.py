from __future__ import annotations

import re

from .config import MAX_TRIP_DAYS, MIN_TRIP_DAYS


class CommandError(ValueError):
    pass


IMMEDIATE_QUERY_COMMAND = "立即查詢"
UNSUPPORTED_ARGUMENT_MESSAGE = (
    "「立即查詢」已不再支援天數參數；查詢條件固定與每日推播相同，請直接傳送「立即查詢」。"
)
TRIP_DAYS_COMMAND = "天數"
RESET_TRIP_DAYS_COMMAND = "重設天數"
INVALID_TRIP_DAYS_MESSAGE = (
    f"天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數，例如："
    f"{TRIP_DAYS_COMMAND} {MIN_TRIP_DAYS + 4}。"
)
RESET_TRIP_DAYS_USAGE_MESSAGE = (
    f"請直接傳送「{RESET_TRIP_DAYS_COMMAND}」，即可重設為預設旅遊天數。"
)
_DIGITS = re.compile(r"^[0-9]+$")


def parse_immediate_command(text: str) -> bool | None:
    """Recognize the immediate-query command.

    Returns True for the exact command, None when the text is not the
    command at all, and raises CommandError for the retired arguments form
    so its sender learns the query conditions are now fixed.
    """
    parts = text.strip().split()
    if not parts or parts[0] != IMMEDIATE_QUERY_COMMAND:
        return None
    if len(parts) > 1:
        raise CommandError(UNSUPPORTED_ARGUMENT_MESSAGE)
    return True


def parse_trip_days_command(text: str) -> tuple[str, int | None] | None:
    """Parse personalized trip-days commands.

    Returns ``("set_trip_days", N)`` for ``天數 N``, ``("get_trip_days",
    None)`` for exact ``天數``, ``("reset_trip_days", None)`` for exact
    ``重設天數``, and None when the text is not one of these commands.
    Malformed arguments raise CommandError without changing any setting.
    """
    parts = text.strip().split()
    if not parts:
        return None

    if parts[0] == RESET_TRIP_DAYS_COMMAND:
        if len(parts) != 1:
            raise CommandError(RESET_TRIP_DAYS_USAGE_MESSAGE)
        return ("reset_trip_days", None)

    if parts[0] != TRIP_DAYS_COMMAND:
        return None

    if len(parts) == 1:
        return ("get_trip_days", None)
    if len(parts) != 2 or not _DIGITS.fullmatch(parts[1]):
        raise CommandError(INVALID_TRIP_DAYS_MESSAGE)
    # Reject huge digit strings before int() so Python's int-string conversion
    # limit cannot turn a malformed command into an unhandled ValueError.
    digits = parts[1].lstrip("0") or "0"
    if len(digits) > len(str(MAX_TRIP_DAYS)):
        raise CommandError(INVALID_TRIP_DAYS_MESSAGE)
    value = int(digits)
    if value < MIN_TRIP_DAYS or value > MAX_TRIP_DAYS:
        raise CommandError(INVALID_TRIP_DAYS_MESSAGE)
    return ("set_trip_days", value)
