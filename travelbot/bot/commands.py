from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from ..criteria import (
    SearchValidationError,
    normalize_airline_code,
    parse_date_value,
)
from .base import LINE_CHANNEL, TELEGRAM_CHANNEL


class CommandError(ValueError):
    pass


# LINE uses the same English command tokens as Telegram's corresponding
# commands, plus a LINE-only /help command; both channels keep Chinese copy.
QUERY_COMMAND = "/query"
DESTINATION_COMMAND = "/destination"
DATE_COMMAND = "/dates"
AIRLINES_COMMAND = "/airlines"
NOTIFY_COMMAND = "/notify"
RESET_COMMAND = "/reset"
HELP_COMMAND = "/help"
_NOTIFY_TIME_PATTERN = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")

QUERY_USAGE_MESSAGE = f"請直接傳送「{QUERY_COMMAND}」執行立即查詢。"
DESTINATION_USAGE_MESSAGE = (
    f"用法：{DESTINATION_COMMAND} <3碼IATA>，例如：{DESTINATION_COMMAND} FUK。"
)
DATE_USAGE_MESSAGE = (
    f"用法：{DATE_COMMAND} <出發日> <回程日>，"
    f"例如：{DATE_COMMAND} 2027-02-08 2027-02-15。"
)
INVALID_DATE_MESSAGE = "日期格式需為 YYYY-MM-DD。"
AIRLINES_USAGE_MESSAGE = (
    f"用法：{AIRLINES_COMMAND} 查看清單，或 "
    f"{AIRLINES_COMMAND} toggle <2碼代碼>、"
    f"{AIRLINES_COMMAND} add、{AIRLINES_COMMAND} reset。"
)
INVALID_AIRLINE_MESSAGE = "航空公司代碼需為 2 碼英數，例如：/airlines toggle CI。"
NOTIFY_USAGE_MESSAGE = (
    "用法：/notify 查看目前推播狀態、"
    "/notify HH:MM（24 小時制，例如 09:00）開啟並設定每日推播時間，"
    "或 /notify off 關閉。"
)
RESET_USAGE_MESSAGE = f"請直接傳送「{RESET_COMMAND}」，即可清除個人設定。"
HELP_USAGE_MESSAGE = f"請直接傳送「{HELP_COMMAND}」查看指令說明。"

# Every LINE bot message carries these quick reply command buttons in order.
LINE_COMMAND_BUTTONS: tuple[tuple[str, str], ...] = (
    ("立即查詢", QUERY_COMMAND),
    ("目的地", DESTINATION_COMMAND),
    ("航空", AIRLINES_COMMAND),
    ("日期", DATE_COMMAND),
    ("推播", NOTIFY_COMMAND),
    ("重設", RESET_COMMAND),
    ("指令說明", HELP_COMMAND),
)

TELEGRAM_QUERY_COMMAND = "/query"
TELEGRAM_DESTINATION_COMMAND = "/destination"
TELEGRAM_DATES_COMMAND = "/dates"
TELEGRAM_AIRLINES_COMMAND = "/airlines"
TELEGRAM_NOTIFY_COMMAND = "/notify"
TELEGRAM_RESET_COMMAND = "/reset"

TELEGRAM_QUERY_USAGE_MESSAGE = (
    f"請直接傳送「{TELEGRAM_QUERY_COMMAND}」執行立即查詢。"
)
TELEGRAM_DESTINATION_USAGE_MESSAGE = (
    f"用法：{TELEGRAM_DESTINATION_COMMAND} <3碼IATA>，例如："
    f"{TELEGRAM_DESTINATION_COMMAND} FUK。"
)
TELEGRAM_DATE_USAGE_MESSAGE = (
    f"用法：{TELEGRAM_DATES_COMMAND} <出發日> <回程日>，"
    f"例如：{TELEGRAM_DATES_COMMAND} 2027-02-08 2027-02-15。"
)
TELEGRAM_AIRLINES_USAGE_MESSAGE = (
    f"用法：{TELEGRAM_AIRLINES_COMMAND} 查看清單，或 "
    f"{TELEGRAM_AIRLINES_COMMAND} toggle <2碼代碼>、"
    f"{TELEGRAM_AIRLINES_COMMAND} add、{TELEGRAM_AIRLINES_COMMAND} reset。"
)
TELEGRAM_INVALID_AIRLINE_MESSAGE = (
    "航空公司代碼需為 2 碼英數，例如：/airlines toggle CI。"
)
TELEGRAM_NOTIFY_USAGE_MESSAGE = (
    "用法：/notify 查看目前推播狀態、"
    "/notify HH:MM（24 小時制，例如 09:00）開啟並設定每日推播時間，"
    "或 /notify off 關閉。"
)
TELEGRAM_RESET_USAGE_MESSAGE = (
    f"請直接傳送「{TELEGRAM_RESET_COMMAND}」，即可清除個人設定。"
)

# Registered with Telegram's setMyCommands (command names must be Latin).
TELEGRAM_COMMAND_MENU: tuple[tuple[str, str], ...] = (
    ("start", "開始使用與查看指令說明"),
    ("query", "立即查詢目前設定"),
    ("destination", "查看或設定目的地（3碼IATA）"),
    ("airlines", "查看或設定航空公司清單"),
    ("dates", "查看或設定出發與回程日期"),
    ("notify", "查看或設定每日推播（HH:MM／off）"),
    ("reset", "清除個人設定，回復預設"),
)

@dataclass(frozen=True)
class CommandVocabulary:
    query: str
    destination: str
    dates: str
    airlines: str
    notify: str
    reset: str
    query_usage: str
    destination_usage: str
    date_usage: str
    invalid_date: str
    airlines_usage: str
    invalid_airline: str
    notify_usage: str
    reset_usage: str
    help: str = ""
    help_usage: str = ""


LINE_VOCABULARY = CommandVocabulary(
    query=QUERY_COMMAND,
    destination=DESTINATION_COMMAND,
    dates=DATE_COMMAND,
    airlines=AIRLINES_COMMAND,
    notify=NOTIFY_COMMAND,
    reset=RESET_COMMAND,
    query_usage=QUERY_USAGE_MESSAGE,
    destination_usage=DESTINATION_USAGE_MESSAGE,
    date_usage=DATE_USAGE_MESSAGE,
    invalid_date=INVALID_DATE_MESSAGE,
    airlines_usage=AIRLINES_USAGE_MESSAGE,
    invalid_airline=INVALID_AIRLINE_MESSAGE,
    notify_usage=NOTIFY_USAGE_MESSAGE,
    reset_usage=RESET_USAGE_MESSAGE,
    help=HELP_COMMAND,
    help_usage=HELP_USAGE_MESSAGE,
)

TELEGRAM_VOCABULARY = CommandVocabulary(
    query=TELEGRAM_QUERY_COMMAND,
    destination=TELEGRAM_DESTINATION_COMMAND,
    dates=TELEGRAM_DATES_COMMAND,
    airlines=TELEGRAM_AIRLINES_COMMAND,
    notify=TELEGRAM_NOTIFY_COMMAND,
    reset=TELEGRAM_RESET_COMMAND,
    query_usage=TELEGRAM_QUERY_USAGE_MESSAGE,
    destination_usage=TELEGRAM_DESTINATION_USAGE_MESSAGE,
    date_usage=TELEGRAM_DATE_USAGE_MESSAGE,
    invalid_date=INVALID_DATE_MESSAGE,
    airlines_usage=TELEGRAM_AIRLINES_USAGE_MESSAGE,
    invalid_airline=TELEGRAM_INVALID_AIRLINE_MESSAGE,
    notify_usage=TELEGRAM_NOTIFY_USAGE_MESSAGE,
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
    date_start: date | None = None
    date_end: date | None = None
    airline_code: str | None = None
    notify_time: str | None = None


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

    if head == vocabulary.notify:
        if len(parts) == 1:
            return SlashCommand("get_notify")
        if len(parts) == 2:
            if parts[1] == "off":
                return SlashCommand("disable_notify")
            if _NOTIFY_TIME_PATTERN.fullmatch(parts[1]):
                return SlashCommand("set_notify", notify_time=parts[1])
        raise CommandError(vocabulary.notify_usage)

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

    if head == vocabulary.airlines:
        if len(parts) == 1:
            return SlashCommand("get_airlines")
        if len(parts) == 2 and parts[1] == "add":
            return SlashCommand("add_airlines")
        if len(parts) == 2 and parts[1] == "reset":
            return SlashCommand("reset_airlines")
        if len(parts) == 3 and parts[1] == "toggle":
            try:
                code = normalize_airline_code(parts[2])
            except SearchValidationError as error:
                raise CommandError(vocabulary.invalid_airline) from error
            return SlashCommand("toggle_airlines", airline_code=code)
        raise CommandError(vocabulary.airlines_usage)

    return None
