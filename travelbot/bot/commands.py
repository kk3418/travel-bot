from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ..config import MAX_TRIP_DAYS, MIN_TRIP_DAYS
from ..criteria import (
    SearchValidationError,
    parse_date_value,
    parse_trip_days_value,
)
from .base import LINE_CHANNEL, TELEGRAM_CHANNEL


class CommandError(ValueError):
    pass


# LINE uses the same English command tokens as Telegram's corresponding
# commands, plus a LINE-only /help command; both channels keep Chinese copy.
QUERY_COMMAND = "/query"
DESTINATION_COMMAND = "/destination"
TRIP_DAYS_COMMAND = "/days"
DATE_COMMAND = "/dates"
RESET_COMMAND = "/reset"
HELP_COMMAND = "/help"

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
HELP_USAGE_MESSAGE = f"請直接傳送「{HELP_COMMAND}」查看指令說明。"

# Every LINE bot message carries these quick reply command buttons in order.
LINE_COMMAND_BUTTONS: tuple[tuple[str, str], ...] = (
    ("立即查詢", QUERY_COMMAND),
    ("目的地", DESTINATION_COMMAND),
    ("天數", TRIP_DAYS_COMMAND),
    ("日期", DATE_COMMAND),
    ("重設", RESET_COMMAND),
    ("指令說明", HELP_COMMAND),
)

# Telegram uses English command tokens with Traditional Chinese copy.
TELEGRAM_QUERY_COMMAND = "/query"
TELEGRAM_DESTINATION_COMMAND = "/destination"
TELEGRAM_DAYS_COMMAND = "/days"
TELEGRAM_DATES_COMMAND = "/dates"
TELEGRAM_RESET_COMMAND = "/reset"

TELEGRAM_QUERY_USAGE_MESSAGE = (
    f"請直接傳送「{TELEGRAM_QUERY_COMMAND}」執行立即查詢。"
)
TELEGRAM_DESTINATION_USAGE_MESSAGE = (
    f"用法：{TELEGRAM_DESTINATION_COMMAND} <3碼IATA>，例如："
    f"{TELEGRAM_DESTINATION_COMMAND} FUK。"
)
TELEGRAM_INVALID_TRIP_DAYS_MESSAGE = (
    f"天數需為 {MIN_TRIP_DAYS}～{MAX_TRIP_DAYS} 的整數，例如："
    f"{TELEGRAM_DAYS_COMMAND} {MIN_TRIP_DAYS + 4}。"
)
TELEGRAM_DATE_USAGE_MESSAGE = (
    f"用法：{TELEGRAM_DATES_COMMAND} <YYYY-MM-DD> <YYYY-MM-DD>，"
    f"例如：{TELEGRAM_DATES_COMMAND} 2027-02-08 2027-02-21。"
)
TELEGRAM_RESET_USAGE_MESSAGE = (
    f"請直接傳送「{TELEGRAM_RESET_COMMAND}」，即可清除個人設定。"
)

# Registered with Telegram's setMyCommands (command names must be Latin).
TELEGRAM_COMMAND_MENU: tuple[tuple[str, str], ...] = (
    ("start", "開始使用與查看指令說明"),
    ("query", "立即查詢目前設定"),
    ("destination", "查看或設定目的地（3碼IATA）"),
    ("days", "查看或設定旅遊天數"),
    ("dates", "查看或設定搜索日期區間"),
    ("reset", "清除個人設定，回復預設"),
)

@dataclass(frozen=True)
class CommandVocabulary:
    query: str
    destination: str
    trip_days: str
    dates: str
    reset: str
    query_usage: str
    destination_usage: str
    invalid_trip_days: str
    date_usage: str
    invalid_date: str
    reset_usage: str
    help: str = ""
    help_usage: str = ""


LINE_VOCABULARY = CommandVocabulary(
    query=QUERY_COMMAND,
    destination=DESTINATION_COMMAND,
    trip_days=TRIP_DAYS_COMMAND,
    dates=DATE_COMMAND,
    reset=RESET_COMMAND,
    query_usage=QUERY_USAGE_MESSAGE,
    destination_usage=DESTINATION_USAGE_MESSAGE,
    invalid_trip_days=INVALID_TRIP_DAYS_MESSAGE,
    date_usage=DATE_USAGE_MESSAGE,
    invalid_date=INVALID_DATE_MESSAGE,
    reset_usage=RESET_USAGE_MESSAGE,
    help=HELP_COMMAND,
    help_usage=HELP_USAGE_MESSAGE,
)

TELEGRAM_VOCABULARY = CommandVocabulary(
    query=TELEGRAM_QUERY_COMMAND,
    destination=TELEGRAM_DESTINATION_COMMAND,
    trip_days=TELEGRAM_DAYS_COMMAND,
    dates=TELEGRAM_DATES_COMMAND,
    reset=TELEGRAM_RESET_COMMAND,
    query_usage=TELEGRAM_QUERY_USAGE_MESSAGE,
    destination_usage=TELEGRAM_DESTINATION_USAGE_MESSAGE,
    invalid_trip_days=TELEGRAM_INVALID_TRIP_DAYS_MESSAGE,
    date_usage=TELEGRAM_DATE_USAGE_MESSAGE,
    invalid_date=INVALID_DATE_MESSAGE,
    reset_usage=TELEGRAM_RESET_USAGE_MESSAGE,
)

VOCABULARIES = {
    LINE_CHANNEL: LINE_VOCABULARY,
    TELEGRAM_CHANNEL: TELEGRAM_VOCABULARY,
}


@dataclass(frozen=True)
class SlashCommand:
    action: str
    destination: str | None = None
    trip_days: int | None = None
    date_start: date | None = None
    date_end: date | None = None


def parse_slash_command(
    text: str, channel: str = LINE_CHANNEL
) -> SlashCommand | None:
    """Parse one of the channel's supported slash commands.

    Telegram accepts English command tokens (optionally with an ``@botname``
    suffix used in group chats); LINE accepts the same English setting
    command tokens plus a LINE-only ``/help`` command. Unknown text (including
    retired commands) returns None and is silently ignored. A recognized
    command with malformed arguments raises CommandError without changing any
    setting.
    """
    vocabulary = VOCABULARIES.get(channel)
    if vocabulary is None:
        return None
    parts = text.strip().split()
    if not parts:
        return None
    head = parts[0]
    if (
        channel == TELEGRAM_CHANNEL
        and head.startswith("/")
        and "@" in head
    ):
        head = head.split("@", 1)[0]

    if head == vocabulary.query:
        if len(parts) != 1:
            raise CommandError(vocabulary.query_usage)
        return SlashCommand("query")

    if head == vocabulary.reset:
        if len(parts) != 1:
            raise CommandError(vocabulary.reset_usage)
        return SlashCommand("reset")

    if vocabulary.help and head == vocabulary.help:
        if len(parts) != 1:
            raise CommandError(vocabulary.help_usage)
        return SlashCommand("help")

    if head == vocabulary.destination:
        if len(parts) == 1:
            return SlashCommand("get_destination")
        if len(parts) == 2:
            return SlashCommand("set_destination", destination=parts[1])
        raise CommandError(vocabulary.destination_usage)

    if head == vocabulary.trip_days:
        if len(parts) == 1:
            return SlashCommand("get_trip_days")
        if len(parts) != 2:
            raise CommandError(vocabulary.invalid_trip_days)
        try:
            value = parse_trip_days_value(parts[1])
        except SearchValidationError as error:
            raise CommandError(vocabulary.invalid_trip_days) from error
        return SlashCommand("set_trip_days", trip_days=value)

    if head == vocabulary.dates:
        if len(parts) == 1:
            return SlashCommand("get_dates")
        if len(parts) != 3:
            raise CommandError(vocabulary.date_usage)
        try:
            start = parse_date_value(parts[1], field="date_start")
            end = parse_date_value(parts[2], field="date_end")
        except SearchValidationError as error:
            raise CommandError(vocabulary.invalid_date) from error
        return SlashCommand("set_dates", date_start=start, date_end=end)

    return None
