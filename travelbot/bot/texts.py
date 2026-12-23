"""Channel-neutral message templates (moved from ``service.py``).

Pure copy with no logic. ``service.py`` re-exports these names so
callers that import them from ``travelbot.service`` keep working; the
prompt templates are shared by both channels (they were historically
named with a ``TELEGRAM_`` prefix that predated the merged
LINE/Telegram interactive flow).
"""

SOURCE_UNCONFIGURED_MESSAGE = "目前尚未設定可用查價來源，無法查詢機票"
QUERY_IN_PROGRESS_MESSAGE = "查詢中，完成後會再傳送結果。"
NO_PUSH_CONTENT_MESSAGE = "今日無符合條件的推播內容。"
QUOTA_EXHAUSTED_MESSAGE = "查價額度已用盡，請明天再試。"
RATE_LIMITED_MESSAGE = "查詢次數過多，請稍後再試。"
GLOBAL_ERROR_MESSAGE = "查詢暫時無法完成，請稍後再試。"
WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    "可用指令：\n"
    "/query — 立即查詢目前設定\n"
    "/destination [3碼IATA] — 查看或設定目的地\n"
    "/airlines — 查看或設定航空公司清單\n"
    "/dates [出發日] [回程日] — 查看或設定出發與回程日期\n"
    "/notify [HH:MM|off] — 查看或設定每日推播時間（24 小時制）\n"
    "/reset — 清除個人設定，回復預設"
)
LINE_WELCOME_MESSAGE_TEMPLATE = (
    "歡迎使用機票提醒 bot！\n"
    "目前航線：{origin} ⇄ {destination}\n"
    "可用方式：\n"
    "/query — 立即查詢目前設定\n"
    "/help — 取得設定頁連結（桌面版也可用）\n"
    "也可使用訊息下方的「立即查詢」與「設定」按鈕。"
)
LINE_HELP_MESSAGE = (
    "需要調整目的地、出發與回程日期、航空公司或每日推播時間嗎？\n"
    "請點擊下方「開啟設定」開啟設定頁；行動版也可使用訊息下方的「設定」按鈕。"
)
DESTINATION_PROMPT_TEMPLATE = (
    "目前旅遊目的地：{destination}（出發地：{origin}）。\n"
    "請回覆新的目的地（3 碼 IATA，例如 KIX）。"
)
DATES_START_PROMPT_TEMPLATE = (
    "目前出發日期：{date_start}（回程日期：{date_end}）。\n"
    "請選擇或回覆出發日期（YYYY-MM-DD）。"
)
DATES_END_PROMPT_TEMPLATE = (
    "出發日期：{date_start}。\n"
    "請選擇或回覆回程日期（YYYY-MM-DD）。"
)
AIRLINES_ADD_PROMPT = "請回覆要新增的航空公司代碼（2 碼英數，例如 CI）。"
AIRLINES_AT_LEAST_ONE_MESSAGE = "至少需保留 1 家航空公司。"
