# 設定

## `config.json`

```json
{
  "timezone": "Asia/Taipei",
  "origin": "TPE",
  "destination": "FUK",
  "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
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
- `airlines`：航空公司 2 碼英數預設 allowlist（非空、去重；loading 時保留 config 順序，查詢 criteria 會正規化排序）。LINE 與 Telegram 使用者都透過共用設定網頁的航空公司多選下拉（內建航空公司名稱對照表全部＋自訂代碼）個人增減／新增任意 2 碼；網頁已無「重設航空公司」按鈕。個人清單是 allowlist，只顯示清單內可見航空公司；allowlist 是上限，不保證每條航線都有直飛或 1 次轉機。航空公司代碼為 2 碼英數（IATA／英數代碼），機場為 3 碼 IATA；fast-flights 不提供名稱→代號查詢，名稱對照表與目的地機場清單皆為 repo 內靜態資料（見 `web-settings.md`）。
- 日期：不再是 config 欄位；個人未設定時用當日動態預設（明天出發、+7 天回程），設定過固定日期跨日後若出發日早於今天則自動順延至明天起並維持原本天數。設定網頁日期使用原生 datepicker，只限制出發日不早於今天、回程日不早於出發日，**沒有 180／30 天上限**；API 亦沿用既有 criteria 驗證、不設上限。
- `daily_search_limit`：每日實際呼叫 Google Flights 上限（1～1000，未設定預設 10）；全體使用者和 HTTP API 共用，排程也計次。次數存 SQLite、重啟不重置、跨日歸零；claim 在呼叫 provider 前計次（provider 失敗仍計 1 次）。
- `rate_limit`：選填物件，含 `max_queries`（整數 1～1000，預設 10）與 `window_minutes`（整數 1～1440，預設 60）；省略或 `{}` 用預設，非物件／非整數／布林／`null`／超出範圍會啟動失敗。這是全體使用者與所有入口共用的全域**滑動視窗**上限：只計實際呼叫 provider 的搜尋（快取命中、未設定來源、無有效出發日、驗證失敗與被擋下的請求都不計）；provider 失敗或逾時在 claim 後仍計。事件時間戳存 SQLite、重啟不重置；恰在 `now - window_minutes` 的事件已過期。LINE／Telegram `/query`、LINE 設定網頁查詢與 HTTP `/explore-flights-price` 在需要實際搜尋前檢查視窗，達上限即擋下並回覆稍後再試訊息（LINE 設定網頁回 200 `status=rate_limited`）；每日排程／手動推播的搜尋仍會計入事件但不被短時限流阻擋（只受 `daily_search_limit` 限制）。`daily_search_limit` 與短時限流同時觸發時，每日額度用盡優先。
- 每日推播時間不再是 config 欄位：`schedule`／`daily_at` 已移除（留著會啟動失敗），改由每位使用者在 LINE／Telegram 共用設定網頁設定；預設全體關閉。`trip_days`、`date_start`／`date_end` 也不再由 config 設定（視為不支援 key，留著會啟動失敗）；其他已移除 key（`destinations_file`、`origin_airports`、`default_trip_days`、`exchange_rates_to_twd`、`search_window_days`、`monitors` 等）留著也會啟動失敗。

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
```

- `PUBLIC_BASE_URL`：**必填**，LINE 與 Telegram 設定頁入口（LINE quick reply「設定」、`/help` Flex 按鈕、Telegram `/help`／`/start` inline URL 按鈕）的公開 HTTPS 根網址；必須是合法 `https://` 絕對 URL、不可含 path／query／fragment／帳密，尾端斜線會正規化移除，例如既有 ngrok reserved domain `https://<domain>`。缺少或非法時 `load_settings` 拋 `ConfigurationError`、服務啟動失敗並回明確訊息（不會靜默降級）。部署新版前先更新 `.env`，再重啟服務；舊版 rollback 會忽略此變數。測試／`scripts/live_behavior_check.py` 需提供合法值。
- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（見 `telegram.md`）。
- `HTTP_QUERY_TOKEN` 空白＝`GET /explore-flights-price` 回 503（見 `http-api.md`）；與設定網頁 token 完全分離，不用於網頁認證。
- `TRAVEL_BOT_CONFIG`：config 檔路徑（預設 `config.json`）。

### 舊 allowlist 變數（一次性匯入）

`LINE_ALLOWED_USER_IDS`（空白時依序 fallback `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`）與 `TELEGRAM_ALLOWED_CHAT_IDS`（逗號分隔）只在資料庫**首次啟動**時一次性匯入登記名單（與既有登記合併去重）並寫入已匯入旗標；之後修改／清空／移除、重啟都不會再匯入，也不再用於權限或推播名單。未設定不影響開放使用。之後的管理方式：follow／`/start` 登記、LINE unfollow 移除，或直接改資料庫。

## 個人設定的儲存

個人設定（目的地、日期、航空公司 override）、每日推播設定、每人每日推播狀態、登記名單、短時搜尋事件與 LINE／Telegram 共用設定網頁 token 存 SQLite（`user_airline_settings`、`user_notify_settings`、`user_daily_push_state`、`line_web_short_tokens`、`line_web_long_tokens` 為 additive tables）；新增 tables 不 bump schema version（維持 v3，保留既有資料與設定），未來若版本提升會 drop 可重建資料（不寫 migration）。

- 既有 v3 資料表（`user_search_settings`、`user_airline_settings`、`user_notify_settings`、`user_daily_push_state`、`registered_recipients`、`webhook_events`、`source_budget_daily`、`search_events`、`app_metadata`、`telegram_poll_state`）內容與 schema 不變。
- `line_web_short_tokens(token_hash PK, user_key, expires_at_us, used_at_us, created_at_us)`：短效 token SHA-256 雜湊、綁定 `line:<userId>` 或 `telegram:<chat id>`、10 分鐘效期、一次性消費（`used_at_us`）；不存明文。
- `line_web_long_tokens(token_hash PK, user_key, expires_at_us, created_at_us)`：長效 token SHA-256 雜湊、綁定 `line:<userId>` 或 `telegram:<chat id>`、新簽發 1 天（24 小時）效期；**既有未過期列也以 `min(expires_at_us, created_at_us + 24 小時)` 為有效上限**（查詢時檢查，不改寫既有列；已簽發超過 24 小時者升級後立即失效）；每次短效換發新增一列，不撤銷其他未過期者；不存明文。
- 建立短效 token 時順手清理已過期列；清理只刪 token 表過期列，不碰個人設定或登記名單。
