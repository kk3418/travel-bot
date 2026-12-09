from __future__ import annotations


class CommandError(ValueError):
    pass


def parse_immediate_command(text: str, default_trip_days: int) -> int | None:
    parts = text.strip().split()
    if not parts or parts[0] != "立即查詢":
        return None
    if len(parts) == 1:
        return default_trip_days
    if len(parts) != 2 or not parts[1].isdigit():
        raise CommandError("請使用「立即查詢」或「立即查詢 5」格式。")
    days = int(parts[1])
    if not 1 <= days <= 60:
        raise CommandError("旅遊天數請輸入 1 至 60 天。")
    return days
