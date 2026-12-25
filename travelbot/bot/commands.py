from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .base import LINE_CHANNEL, TELEGRAM_CHANNEL


class CommandError(ValueError):
    pass


# Both LINE and Telegram keep only /query and /help; all personal settings
# moved to the shared web settings page.
QUERY_COMMAND = "/query"
HELP_COMMAND = "/help"

QUERY_USAGE_MESSAGE = f"請直接傳送「{QUERY_COMMAND}」執行立即查詢。"
HELP_USAGE_MESSAGE = f"請直接傳送「{HELP_COMMAND}」取得設定頁連結。"

REMOVED_SETTING_COMMANDS = frozenset(
    {
        "/destination",
        "/dates",
        "/airlines",
        "/notify",
        "/reset",
    }
)


def _strip_bot_suffix(head: str) -> str:
    if head.startswith("/") and "@" in head:
        return head.split("@", 1)[0]
    return head


def is_removed_line_setting_command(text: str) -> bool:
    """LINE removed setting commands are ignored before registration."""
    parts = text.strip().split()
    return bool(parts) and parts[0] in REMOVED_SETTING_COMMANDS


def is_removed_telegram_setting_command(text: str) -> bool:
    """Telegram removed setting commands (optionally @botname) are no-ops."""
    parts = text.strip().split()
    if not parts:
        return False
    return _strip_bot_suffix(parts[0]) in REMOVED_SETTING_COMMANDS


_DATE_BUTTON_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_removed_telegram_keyboard_text(text: str) -> bool:
    """Old Telegram date Reply-keyboard buttons sent ISO date strings.

    Those messages are ignored before registration like the removed commands.
    """
    stripped = text.strip()
    if _DATE_BUTTON_TEXT.fullmatch(stripped) is None:
        return False
    try:
        date.fromisoformat(stripped)
    except ValueError:
        return False
    return True


# Registered with Telegram's setMyCommands (command names must be Latin).
TELEGRAM_COMMAND_MENU: tuple[tuple[str, str], ...] = (
    ("start", "開始使用與查看指令說明"),
    ("help", "取得設定頁連結"),
    ("query", "立即查詢目前設定"),
)


@dataclass(frozen=True)
class SlashCommand:
    action: str


def parse_slash_command(
    text: str,
    channel: str = LINE_CHANNEL,
) -> SlashCommand | None:
    """Parse one of the channel's supported slash commands.

    Both channels accept only ``/query`` and ``/help``. Telegram also strips
    an ``@botname`` suffix in group-style commands. Removed setting commands
    return None (the service ignores them before side effects); recognized
    commands with malformed arguments raise CommandError.
    """
    parts = text.strip().split()
    if not parts:
        return None
    head = parts[0]
    if channel == TELEGRAM_CHANNEL:
        head = _strip_bot_suffix(head)
    elif channel != LINE_CHANNEL:
        return None

    if head == QUERY_COMMAND:
        if len(parts) != 1:
            raise CommandError(QUERY_USAGE_MESSAGE)
        return SlashCommand("query")
    if head == HELP_COMMAND:
        if len(parts) != 1:
            raise CommandError(HELP_USAGE_MESSAGE)
        return SlashCommand("help")
    return None
