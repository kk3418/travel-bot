# 設定

## `config.json`

```json
{
  "timezone": "Asia/Taipei",
  "origin": "TPE",
  "destination": "FUK",
  "daily_search_limit": 10,
  "rate_limit": {
    "max_queries": 10,
    "window_minutes": 60
  },
  "state_file": "data/travelbot.sqlite3"
}
```

- `timezone`：選填，預設 `Asia/Taipei`；需為有效 IANA 時區名稱（非法值會啟動失敗）。所有本地時間（每日推播到點、日期預設與順延、限流視窗歸零）以此時計。
- `origin`／`destination`：IATA 3 碼，需不同；`destination` 是未設定個人 override 的預設值。
- 航空公司：查詢**預設不限航空公司**，不帶航空公司 filter 搜尋 Google Flights 全部結果，也不因航空公司不在 repo 對照表或 allowlist 而略過（Google Flights 回傳的結構合法航班皆可顯示）。要限制時由 LINE／Telegram 使用者在共用設定網頁勾選「僅限特定航空」並從航空公司多選下拉（內建 129 家對照表＋任意 2 碼自訂代碼）選取至少 1 家；**限制查詢同樣不帶 Google airline filter**（抓回全部再由本地篩選），任一段的行銷或承攬航空任一在所選清單內即接受整趟行程（A 行銷／B 承攬的共享班號選 A 或選 B 都可查到；承攬不需在清單或對照表；多段其他段不要求；任一段 raw 行銷／承攬無法辨識仍 fail-closed 略過）。限制與不限模式的共享班號（任一段承攬不在該段行銷集合內）都這樣顯示：`airline_code` 為主要行銷代碼（第一段第一個有效行銷條目）、`airline` 為行銷名稱（不含後綴）、`airline_tag` 為 `承攬：共享段承攬名稱`（只列共享段，依航段順序以承攬代碼去重、以「、」分隔；名稱缺時取該段→metadata→代碼）；無共享段 `airline_tag=""`；LINE／Telegram 空間不足與設定頁窄版可降級為精簡 tag「承攬」。轉機次數上限為個人設定（未設定／`null`＝不限，可選 `0` 直飛／`1` 最多轉機 1 次／`2` 最多轉機 2 次）；不再有直飛無結果自動 fallback 查轉機，每次查詢只呼叫 provider 一次。`config.json` 已無 `airlines` 欄位；舊 config 若殘留 `airlines`（任何值）會**忽略**、不影響啟動。航空公司代碼為 2 碼英數（IATA／英數代碼），機場為 3 碼 IATA；Google Flights 沒有可供本服務使用的名稱→代號查詢 API，名稱對照表與目的地機場清單（每筆含繁中 `country`）皆為 repo 內靜態資料、僅供設定頁勾選與顯示（見 `web-settings.md`）。
- 日期：個人未設定時用當日動態預設（明天出發、+7 天回程）；設定固定日期跨日後若出發日早於今天，會自動順延至明天起並維持相同天數。設定網頁日期使用原生 datepicker，只限制出發日不早於今天、回程日不早於出發日，無區間上限；API 與 criteria 驗證規則相同。
- `daily_search_limit`：每日實際呼叫 provider（Google Flights／Skyscanner）上限（1～1000，未設定預設 10）；全體使用者和 HTTP API 共用，排程也計次。次數存 SQLite、重啟不重置、跨日歸零；每次 cache miss 呼叫 provider 前 claim 1 次（provider 失敗仍計 1 次）；已移除直飛→轉機 fallback，每次查詢最多 1 次 provider 呼叫，不再有第二次計次。個人「回傳筆數」為個人設定（5／10／15／20／25，所有使用者預設 5），套用到每日推播與所有個人查詢（LINE／Telegram `/result`、設定頁「立即查詢」）；`/explore-flights-price` 無個人設定，維持最多 25 筆。若需要更高每日容量請調高本機 `config.json`。
- `rate_limit`：選填物件，含 `max_queries`（整數 1～1000，預設 10）與 `window_minutes`（整數 1～1440，預設 60）；省略或 `{}` 用預設，非物件／非整數／布林／`null`／超出範圍會啟動失敗。這是全體使用者與所有入口共用的全域**滑動視窗**上限：只計實際呼叫 provider 的搜尋（每次 cache miss 最多 1 次；快取命中、未設定來源、無有效出發日、驗證失敗與被擋下的請求都不計）；provider 失敗或逾時在 claim 後仍計。事件時間戳存 SQLite、重啟不重置；恰在 `now - window_minutes` 的事件已過期。LINE／Telegram `/result`、LINE 設定網頁查詢與 HTTP `/explore-flights-price` 在需要實際搜尋前檢查視窗，達上限即擋下並回覆稍後再試訊息（LINE 設定網頁回 200 `status=rate_limited`）；每日排程／手動推播的搜尋仍會計入事件但不被短時限流阻擋（只受 `daily_search_limit` 限制）。`daily_search_limit` 與短時限流同時觸發時，每日額度用盡優先。
- `state_file`：SQLite 檔案路徑，預設 `data/travelbot.sqlite3`；相對路徑以 config 檔所在目錄為準。
- 每日推播時間與日期由個人設定管理：每位使用者在 LINE／Telegram 共用設定網頁設定每日推播（預設全體關閉）。`config.json` 只接受上列欄位；不受支援的欄位會造成啟動失敗。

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
```

- `PUBLIC_BASE_URL`：**必填**，LINE 與 Telegram 設定頁入口（LINE quick reply「設定」、LINE `/help` Flex 按鈕、Telegram `/start` inline URL 按鈕）的公開 HTTPS 根網址；必須是合法 `https://` 絕對 URL、不可含 path／query／fragment／帳密，尾端斜線會正規化移除（例如 `https://<domain>`）。缺少或非法時 `load_settings` 拋 `ConfigurationError`、服務啟動失敗並回明確訊息（不會靜默降級）。修改 `.env` 後重新啟動服務。測試／`scripts/live_behavior_check.py` 需提供合法值。
- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（見 `telegram.md`）。
- `HTTP_QUERY_TOKEN` 空白＝`GET /explore-flights-price` 回 503（見 `http-api.md`）；與設定網頁 token 完全分離，不用於網頁認證。
- `TRAVEL_BOT_CONFIG`：config 檔路徑（預設 `config.json`）。

## 個人設定與 token 的儲存

個人設定、每日推播設定與狀態、登記名單、短時搜尋事件與 LINE／Telegram 共用設定網頁 token 存於 SQLite（`state_file`）；schema 版本為 v3，版本不合時重建資料庫。

- 資料表：`user_search_settings`（含 `max_stops`、`source`）、`user_airline_settings`、`user_notify_settings`、`user_push_settings`（個人回傳筆數，`result_limit` 預設 5；表名保留相容，適用每日推播與所有個人查詢）、`user_daily_push_state`、`registered_recipients`、`webhook_events`、`source_budget_daily`、`search_events`、`app_metadata`、`telegram_poll_state`、`line_web_short_tokens`、`line_web_long_tokens`。
- 升級遷移：新版首次開啟既有 v3 資料庫時，對 `user_search_settings` 以 idempotent additive migration 新增 `max_stops INTEGER` 與 `source TEXT` 欄位（SQLite `ALTER TABLE`，既有列為 NULL＝不限轉機／預設 Skyscanner；舊 v3 沒有 `max_stops`、已有 `max_stops` 但沒有 `source` 都各自補齊），並以 `CREATE TABLE IF NOT EXISTS user_push_settings(user_id PRIMARY KEY, result_limit INTEGER NOT NULL DEFAULT 5, updated_at)` 新增個人回傳筆數表（舊使用者無列＝預設 5；關閉推播仍保留列；`/api/line-web/settings` 以 top-level `result_limit` 表達，PUT 相容舊版 `notify.result_limit`）；不改 schema version、不 drop 資料表；並一次性清除 `user_airline_settings` 的所有資料列（讓既有使用者改為預設不限航空），在 `app_metadata` 寫入 `legacy_airline_allowlist_cleared_v1=1` 標記；之後使用者重新勾選「僅限特定航空」套用的清單與 `max_stops`／`source` 設定會正常保留、重啟不再清除。維持 v3，recipients／目的地／日期／來源／推播／token／額度與搜尋事件等資料皆保留。`source` 為 `"skyscanner"` 或 `"google"`（NULL 或非法 stored 值視為未設定＝預設 skyscanner）；舊版設定頁 PUT 未帶 `source` 時保留既有選擇。
- `line_web_short_tokens(token_hash PK, user_key, expires_at_us, used_at_us, created_at_us)`：短效 token 只存 SHA-256 雜湊、綁定 `line:<userId>` 或 `telegram:<chat id>`、10 分鐘效期、一次性消費（`used_at_us`）；不存明文。
- `line_web_long_tokens(token_hash PK, user_key, expires_at_us, created_at_us)`：長效 token 只存 SHA-256 雜湊、綁定 `line:<userId>` 或 `telegram:<chat id>`、簽發後 24 小時效期；有效上限為 `min(expires_at_us, created_at_us + 24 小時)`（查詢時檢查）；每次短效換發新增一列，不撤銷其他有效 token；不存明文。
- 建立短效 token 時清理已過期列；清理只刪 token 表過期列，不碰個人設定或登記名單。
