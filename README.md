# 低價機票提醒 Bot（LINE + Telegram）

以 fast-flights 查 Google Flights 來回票價的低價提醒 bot：預設搜尋一條來回航線，LINE／Telegram 個人 1:1 聊天皆可使用（無 allowlist），並提供 token 保護的 HTTP JSON 查詢。LINE／Telegram 的個人設定都透過同一個單頁設定網頁完成（目的地、日期、航空公司、每日推播與立即查詢）；兩邊聊天室只保留查詢（`/result`）與設定入口（LINE `設定` 按鈕／`/help`；Telegram `/start` 按鈕）。每日推播由每位使用者自行開啟／設定時間（預設關閉），於 config `timezone` 到點推播最便宜前 20 筆。

## 功能總覽

- **單一來回日期查詢**：`date_start` 出發、`date_end` 回程；未設定時動態預設「明天出發、+7 天回程」。轉機最多 1 次；結果依總價排序取最便宜前 20 筆。
- **設定網頁（LINE＋Telegram 共用）**：`GET /line/settings` 單頁網頁。LINE 由 quick reply「設定」按鈕或桌面版 `/help` Flex 按鈕開啟；Telegram 由 `/start` 的 inline URL 按鈕「開啟設定」開啟。所有欄位都是草稿編輯，按表單最下方「套用」一次原子儲存；「還原變更」重新載入 server 當下已存值；表單提示用 toast。目的地為可搜尋下拉（東亞／東南亞＋義大利機場清單，仍可輸入清單外 3 碼 IATA）；航空公司為可搜尋多選下拉（內建中英文名稱對照，保留新增 2 碼自訂代碼，無「重設航空公司」）；日期改用原生 datepicker（無 180／30 天上限，出發日改晚時回程日自動調整）；每日推播時間在手機顯示完整鍵盤（可輸入 `HH:MM`）。表單有未套用改動時「立即查詢」會擋下並 toast 提醒先套用；頁面可立即查詢並列出結果。
- **網頁認證**：LINE／Telegram 聊天訊息按鈕附 10 分鐘一次性短效 token，開啟網頁時換發 **1 天（24 小時）**可重複使用長效 token；既有未過期長效 token 也以原簽發時間 + 24 小時為上限縮短。短效／長效 token 只存 SHA-256 雜湊，與既有 `HTTP_QUERY_TOKEN` 完全分離；設定的個人資料 key 為 `line:<userId>` 或 `telegram:<chat id>`，互不影響。
- **LINE 聊天室**：quick reply 只保留「立即查詢」（送出 `/result`）與「設定」2 顆按鈕；`/help` 保留為桌面版設定入口（回傳含「開啟設定」URI 按鈕的 Flex 訊息）。原設定類指令（`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`）、舊 `/query` 與日期選擇器／待填流程已移除並靜默忽略。
- **Telegram**：只保留 `/result`、`/start` 歡迎（`/help` 已移除）；`/start` 回覆繁中訊息、顯示該 chat 當下有效航線並附 inline URL 按鈕「開啟設定」；`setMyCommands` 只註冊 start、result（result 文案「立即查詢」）。原設定指令（`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`）、舊 `/query`、`/help`、待填流程、Reply keyboard 與 inline 月曆全部移除；舊指令靜默忽略且不登記，舊 callback 只回應 `answerCallbackQuery`。
- **個人設定**：目的地、航空公司清單、出發／回程日期、每日推播時間，每位使用者獨立設定，存 SQLite、重啟保留。
- **每日推播**：每位開啟者自訂本地 HH:MM 到點執行；同條件共用一次搜尋與當日快取；服務未運行不補推、每人每日最多一次。
- **共用管線**：每日額度（`daily_search_limit`）與全域短時限流（`rate_limit`）為全體與所有入口（LINE／Telegram／設定網頁／HTTP API）共用；同日同條件快取命中不扣次。
- **HTTP 查詢**：`GET /explore-flights-price` 回傳與聊天 `/result` 同管線的 JSON（既有 Bearer `HTTP_QUERY_TOKEN` 保護，契約不變）。

## 本機啟動

需要 Python 3.10 以上；執行 JS 邏輯測試另需 Node.js（僅測試用，非執行期依賴）。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
cp config.example.json config.json
cp .env.example .env
# 編輯 .env：必填 PUBLIC_BASE_URL（公開 HTTPS 根網址，例如你的 ngrok domain）
.venv/bin/python -m travelbot
# 預設監聽 127.0.0.1:8080；健康檢查 http://127.0.0.1:8080/health
```

`PUBLIC_BASE_URL` 為必填且必須是合法的 `https://` 根網址；缺少或非法時程式啟動失敗並回明確錯誤。LINE／Telegram 訊息中的設定頁連結使用 `{PUBLIC_BASE_URL}/line/settings#token=...`（短效 token 在 fragment，不進 access log）。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

`tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 會以本機 `node` 檢查前端純函式（`travelbot/web/logic.js`）與 `settings.js` 的草稿／套用／還原／toast／查詢防護／航空公司多選／datepicker 行為；未安裝 Node 時該些測試會 skip。fast-flights 真實網路呼叫不在 unit test；需要時另跑 live smoke test（`scripts/live_behavior_check.py`，會自行以暫存設定與 SQLite 執行，需可連網）。

## 文件

| 文件 | 內容 |
| --- | --- |
| [docs/overview.md](docs/overview.md) | 架構與資料流、查詢管線、快取／額度／限流模型 |
| [docs/line.md](docs/line.md) | LINE 行為：quick reply 2 顆按鈕、`/result`、`/help` 桌面入口、舊指令與 postback 忽略、登記與 unfollow |
| [docs/web-settings.md](docs/web-settings.md) | LINE＋Telegram 共用設定網頁、`/api/line-web/*` 契約、短效換 1 天長效 token 與既有縮短、草稿套用／還原／toast／datepicker／航空公司多選／推播行為 |
| [docs/telegram.md](docs/telegram.md) | Telegram 行為：long polling、`/result`／`/start`、inline 開啟設定按鈕、舊指令與 callback 忽略、呈現格式 |
| [docs/configuration.md](docs/configuration.md) | `config.json` 全欄位、`.env` 變數（含必填 `PUBLIC_BASE_URL`）、已移除 key 與舊 allowlist 匯入 |
| [docs/http-api.md](docs/http-api.md) | 既有 `GET /explore-flights-price` 契約與 iPhone 捷徑設置 |
| [docs/known-limitations.md](docs/known-limitations.md) | 已知限制（at-least-once、不補推、單 process、驗證頁、token／網頁限制等） |
| [docs/development.md](docs/development.md) | 環境設置細節、服務啟動慣例、測試與 live smoke test |
