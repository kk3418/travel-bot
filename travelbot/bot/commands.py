from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..config import MAX_TRIP_DAYS, MIN_TRIP_DAYS
from ..criteria import (
    SearchValidationError,
    parse_date_value,
    parse_trip_days_value,
)


class CommandError(ValueError):
    pass


QUERY_COMMAND = "/查詢"
DESTINATION_COMMAND = "/目的地"
TRIP_DAYS_COMMAND = "/天數"
DATE_COMMAND = "/日期"
RESET_COMMAND = "/重設"
QUERY_BUTTON_LABEL = "立即查詢"

QUERY_USAGE_MESSAGE = f"請直接傳送「{QUERY_COMMAND}」執行立即查詢。"
DESTINATION_USAGE_MESSAGE = (
    f"用法：{DESTINATION_COMMAND} <3碼IATA>，例如：{DESTINATION_COMMAND} FUK。"
)
INVALID_TRIP_DAYS_MESSAGE = (
    f"天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數，例如："
    f"{TRIP_DAYS_COMMAND} {MIN_TRIP_DAYS + 4}。"
)
DATE_USAGE_MESSAGE = (
    f"用法：{DATE_COMMAND} <YYYY-MM-DD> <YYYY-MM-DD>，"
    f"例如：{DATE_COMMAND} 2027-02-08 2027-02-21。"
)
INVALID_DATE_MESSAGE = "日期格式需為 YYYY-MM-DD。"
RESET_USAGE_MESSAGE = f"請直接傳送「{RESET_COMMAND}」，即可清除個人設定。"


@dataclass(frozen=True)
class SlashCommand:
    action: str
    destination: str | None = None
    trip_days: int | None = None
    date_start: date | None = None
    date_end: date | None = None


def parse_slash_command(text: str) -> SlashCommand | None:
    """Parse one of the supported Chinese slash commands.

    Unknown text (including retired non-slash commands) returns None and is
    silently ignored. A recognized command with malformed arguments raises
    CommandError without changing any setting.
    """
    parts = text.strip().split()
    if not parts:
        return None
    head = parts[0]

    if head == QUERY_COMMAND:
        if len(parts) != 1:
            raise CommandError(QUERY_USAGE_MESSAGE)
        return SlashCommand("query")

    if head == RESET_COMMAND:
        if len(parts) != 1:
            raise CommandError(RESET_USAGE_MESSAGE)
        return SlashCommand("reset")

    if head == DESTINATION_COMMAND:
        if len(parts) == 1:
            return SlashCommand("get_destination")
        if len(parts) == 2:
            return SlashCommand("set_destination", destination=parts[1])
        raise CommandError(DESTINATION_USAGE_MESSAGE)

    if head == TRIP_DAYS_COMMAND:
        if len(parts) == 1:
            return SlashCommand("get_trip_days")
        if len(parts) != 2:
            raise CommandError(INVALID_TRIP_DAYS_MESSAGE)
        try:
            value = parse_trip_days_value(parts[1])
        except SearchValidationError as error:
            raise CommandError(INVALID_TRIP_DAYS_MESSAGE) from error
        return SlashCommand("set_trip_days", trip_days=value)

    if head == DATE_COMMAND:
        if len(parts) == 1:
            return SlashCommand("get_dates")
        if len(parts) != 3:
            raise CommandError(DATE_USAGE_MESSAGE)
        try:
            start = parse_date_value(parts[1], field="date_start")
            end = parse_date_value(parts[2], field="date_end")
        except SearchValidationError as error:
            raise CommandError(INVALID_DATE_MESSAGE) from error
        return SlashCommand("set_dates", date_start=start, date_end=end)

    return None
