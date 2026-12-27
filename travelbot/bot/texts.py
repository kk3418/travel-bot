"""Channel-neutral message templates used by the bot pipeline."""

from ..web_data import AIRPORT_CATALOG


def _supported_country_names() -> tuple[str, ...]:
    names: list[str] = []
    for airport in AIRPORT_CATALOG:
        country = str(airport.get("country", "")).strip()
        if country and country not in names:
            names.append(country)
    return tuple(names)


SUPPORTED_COUNTRY_NAMES = _supported_country_names()
SUPPORTED_COUNTRIES_LINE = "支援的國家／地區：" + "、".join(SUPPORTED_COUNTRY_NAMES)

def transfer_tag_text(stops: object) -> str:
    """Return the transfer tag for actual outbound stops; direct has none."""
    if isinstance(stops, bool) or not isinstance(stops, int) or stops < 1:
        return ""
    return f"轉機 {stops} 次"
CODESHARE_TAG_PREFIX = "承攬："
CODESHARE_COMPACT_TAG_TEXT = "承攬"
SOURCE_UNCONFIGURED_MESSAGE = "目前尚未設定可用查價來源，無法查詢機票"
QUERY_IN_PROGRESS_MESSAGE = "查詢中，完成後會再傳送結果。"
NO_PUSH_CONTENT_MESSAGE = "今日無符合條件的推播內容。"
QUOTA_EXHAUSTED_MESSAGE = "查價額度已用盡，請明天再試。"
RATE_LIMITED_MESSAGE = "查詢次數過多，請稍後再試。"
GLOBAL_ERROR_MESSAGE = "查詢暫時無法完成，請稍後再試。"
WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    f"{SUPPORTED_COUNTRIES_LINE}\n"
    "可用方式：\n"
    "/result — 立即查詢\n"
    "也可使用訊息下方的「開啟設定」按鈕調整個人設定。"
)
LINE_WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    f"{SUPPORTED_COUNTRIES_LINE}\n"
    "可用方式：\n"
    "/result — 立即查詢\n"
    "/help — 取得設定頁連結（桌面版也可用）\n"
    "也可使用訊息下方的「立即查詢」與「設定」按鈕。"
)
LINE_HELP_MESSAGE = (
    "需要調整目的地、出發與回程日期、航空公司或每日推播時間嗎？\n"
    "請點擊下方「開啟設定」開啟設定頁；行動版也可使用訊息下方的「設定」按鈕。"
)
