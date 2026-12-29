# 設定

## `config.json`

```json
{
  "timezone": "Asia/Taipei",
  "origin": "TPE",
  "destination": "FUK",
  "rate_limit": {
    "max_queries": 15,
    "window_minutes": 60
  },
  "state_file": "data/travelbot.sqlite3"
}
```

- `timezone`：選填，預設 `Asia/Taipei`；需為有效 IANA 時區名稱（非法值啟動失敗）。所有本地時間（推播到點、日期預設與順延、限流視窗）以此計算。
- `origin`／`destination`：IATA 3 碼，需不同；`destination` 是未設定個人 override 的預設值。
- 航空公司：查詢**預設不限航空公司**；要限制時由使用者在共用設定網頁勾選「僅限特定航空」並選取至少 1 家（內建 129 家對照表＋任意 2 碼自訂代碼）。比對與共享班號顯示規則見 `overview.md` 查詢管線。`config.json` 已無 `airlines` 欄位；舊 config 殘留 `airlines`（任何值）會忽略、不影響啟動。轉機次數上限為個人設定（`null`＝不限、`0`／`1`／`2`）。
- 日期：個人未設定時用當日動態預設（明天出發、+7 天回程）；固定日期的順延規則與驗證見 `overview.md` 日期語意。
- `rate_limit`：選填物件，`max_queries`（整數 1～1000，預設 10；repo config 設 15）與 `window_minutes`（整數 1～1440，預設 60）；省略或 `{}` 用預設，非物件／非整數／布林／`null`／超出範圍啟動失敗。**針對單一使用者**的滑動視窗（唯一的限流機制，無每日總額度），事件時間戳與歸屬 key 存 SQLite、重啟不重置；行為與歸屬規則見 `overview.md`。
- `state_file`：SQLite 檔案路徑，預設 `data/travelbot.sqlite3`；相對路徑以 config 檔所在目錄為準。
- 已移除的舊欄位（`REMOVED_CONFIG_KEYS` 清單，如 `trip_days`、`schedule`、`monitors`、`daily_search_limit`）殘留在 config 會啟動失敗並提示移除；其他未知欄位（含 `airlines`）靜默忽略。每日推播為個人設定（預設全體關閉），在共用設定網頁管理。

## `.env`

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
PUBLIC_BASE_URL=https://<your-public-domain>
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
HOST=127.0.0.1
PORT=8080
LOG_LEVEL=INFO
TRAVEL_BOT_CONFIG=config.json
# 選填：覆寫瀏覽器執行檔路徑（預設優先使用 Playwright 管理的 Chromium）
TRAVEL_BOT_CHROME_PATH=
# 選填（開發用）：1／true 時停用 per-user 查詢限流（事件照記）
TRAVEL_BOT_DISABLE_RATE_LIMIT=
```

- `PUBLIC_BASE_URL`：**必填**，設定頁入口按鈕的公開 HTTPS 根網址；必須是合法 `https://` 絕對 URL、不可含 path／query／fragment／帳密，尾端斜線正規化移除。缺少或非法時 `load_settings` 拋 `ConfigurationError`、啟動失敗（不靜默降級）。修改 `.env` 後重啟服務。
- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（見 `telegram.md`）。
- `HTTP_QUERY_TOKEN` 空白＝`GET /explore-flights-price` 回 503（見 `http-api.md`）；與設定網頁 token 完全分離。
- `TRAVEL_BOT_CONFIG`：config 檔路徑（預設 `config.json`）。
- `TRAVEL_BOT_DISABLE_RATE_LIMIT`：選填，值為 `1` 或 `true`（不分大小寫）時停用 per-user 限流檢查（搜尋事件照常記錄）；其他值或未設定＝限流生效。開發用，正式環境留空。

## 個人設定與 token 的儲存（canonical schema）

所有持久狀態存 SQLite（`state_file`）；schema 版本 v3，版本不合時重建資料庫。

- 資料表：`user_search_settings`（含 `max_stops`、`source`）、`user_airline_settings`、`user_notify_settings`、`user_push_settings`（個人回傳筆數 `result_limit`，預設 5；表名保留相容）、`user_push_slot_state`（推播去重 slot，PK `(user_id, local_date, hhmm)`）、`registered_recipients`、`webhook_events`、`search_events`（含 `user_key`，NULL＝系統觸發）、`app_metadata`、`telegram_poll_state`、`line_web_short_tokens`、`line_web_long_tokens`。舊表 `user_daily_push_state` 與 `source_budget_daily` 已停用：新資料庫不再建立，既有資料庫殘留無害，待未來版本升級一併清除。
- 升級遷移（idempotent additive，維持 v3、不 drop 資料）：新版首次開啟既有 v3 DB 時——
  1. `ALTER TABLE user_search_settings` 補 `max_stops INTEGER` 與 `source TEXT` 欄位（既有列 NULL＝不限轉機／預設 Skyscanner；舊 v3 缺哪個補哪個）；
  2. `CREATE TABLE IF NOT EXISTS user_push_settings(user_id PRIMARY KEY, result_limit INTEGER NOT NULL DEFAULT 5, updated_at)`（無列＝預設 5；關閉推播仍保留列）；
  3. `ALTER TABLE search_events` 補 `user_key TEXT` 欄位並建立 `(user_key, occurred_at_us)` 索引（舊事件 NULL＝不計入任何使用者的視窗）；`CREATE TABLE IF NOT EXISTS user_push_slot_state(...)`（新表為空：切換當天已推過、而設定時刻仍在稍後的使用者會再收到一次，屬預期行為）；
  4. 一次性清除 `user_airline_settings` 所有資料列（既有使用者改為預設不限航空），在 `app_metadata` 寫入 `legacy_airline_allowlist_cleared_v1=1` 標記；之後重新套用的清單正常保留、重啟不再清除。
- `source` 為 `"skyscanner"` 或 `"google"`（NULL 或非法 stored 值視為未設定＝預設 skyscanner）。
- `line_web_short_tokens(token_hash PK, user_key, expires_at_us, used_at_us, created_at_us)`：短效 token 只存 SHA-256 雜湊、30 分鐘效期、一次性消費；不存明文。
- `line_web_long_tokens(token_hash PK, user_key, expires_at_us, created_at_us)`：長效 token 只存 SHA-256 雜湊、簽發後 7 天效期（查詢時以 `min(expires_at_us, created_at_us + 7 天)` 檢查）；每次換發新增一列，不撤銷其他有效 token；不存明文。
- 建立短效 token 時清理已過期列；清理只刪 token 表過期列，不碰個人設定或登記名單。
