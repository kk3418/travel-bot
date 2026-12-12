from __future__ import annotations


class CommandError(ValueError):
    pass


IMMEDIATE_QUERY_COMMAND = "立即查詢"
UNSUPPORTED_ARGUMENT_MESSAGE = (
    "「立即查詢」已不再支援天數參數；查詢條件固定與每日推播相同，請直接傳送「立即查詢」。"
)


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
