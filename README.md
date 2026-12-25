# 低價機票提醒 Bot（LINE + Telegram）

以 fast-flights 查 Google Flights 來回票價的低價提醒 bot。LINE 與 Telegram 的個人 1:1 聊天皆可使用：傳送 `/result` 立即查詢機票，透過聊天室按鈕開啟同一個單頁設定網頁調整目的地、日期、航空公司與每日推播；每日推播由每位使用者自行開啟並設定時間（預設關閉），於 config `timezone` 到點推播最便宜前 20 筆。

## 功能總覽

- **查詢機票**：在 LINE／Telegram 傳送 `/result`，或在設定網頁按「立即查詢」。未設定日期時預設「明天出發、+7 天回程」；轉機最多 1 次，結果依總價排序取最便宜前 20 筆。
- **設定個人條件**：LINE 可由訊息下方 quick reply 的「設定」按鈕開啟設定頁（桌面版可輸入 `/help` 後點「開啟設定」）；Telegram 可傳送 `/start` 後點回覆訊息的「開啟設定」按鈕。兩邊共用同一個設定頁。
- **設定頁操作**：所有欄位都是草稿，修改後按表單最下方「套用」一次儲存；按「還原變更」重新載入目前儲存的設定。
  - 目的地：可搜尋下拉，也可直接輸入清單外的合法 3 碼 IATA。
  - 日期：原生 datepicker，出發日可選今天或之後任一天，回程日不得早於出發日。
  - 航空公司：可搜尋多選下拉，可新增 2 碼自訂代碼，至少需選 1 家。
  - 每日推播：開關與 `HH:MM` 時間；時間在手機顯示完整鍵盤。
- **聊天室使用方式**：
  - LINE：傳送 `/result` 查詢；訊息 quick reply 提供「立即查詢」與「設定」兩顆按鈕；`/help` 回覆含「開啟設定」按鈕的設定頁連結。
  - Telegram：傳送 `/result` 查詢；`/start` 顯示目前航線、查詢方式與「開啟設定」按鈕；指令選單提供 `start`、`result`。
- **個人設定**：每位使用者的目的地、航空公司清單、出發／回程日期與每日推播設定各自獨立保存，重啟後保留。
- **每日推播**：每位開啟者依自訂的本地 `HH:MM` 到點查詢；同條件不重複查價；每人每日最多一次，服務未運行或時間已過不補推。
- **額度與限流**：每日查詢額度（`daily_search_limit`）與全域短時限流（`rate_limit`）由所有使用者與所有入口（LINE／Telegram／設定網頁／HTTP API）共用；同日同條件不重複查價、不扣額度。
- **HTTP 查詢**：`GET /explore-flights-price` 回傳與聊天查詢相同管線的 JSON，以 Bearer `HTTP_QUERY_TOKEN` 保護。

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
| [docs/line.md](docs/line.md) | LINE 行為：quick reply 按鈕、`/result`、`/help`、設定頁入口、登記與 unfollow |
| [docs/web-settings.md](docs/web-settings.md) | LINE＋Telegram 共用設定網頁、`/api/line-web/*` 契約、token 認證、草稿套用／還原／toast／datepicker／航空公司多選／推播行為 |
| [docs/telegram.md](docs/telegram.md) | Telegram 行為：long polling、`/result`／`/start`、inline 開啟設定按鈕、呈現格式 |
| [docs/configuration.md](docs/configuration.md) | `config.json` 全欄位、`.env` 變數（含必填 `PUBLIC_BASE_URL`）、個人設定與 token 儲存 |
| [docs/http-api.md](docs/http-api.md) | `GET /explore-flights-price` 契約與 iPhone 捷徑設置 |
| [docs/known-limitations.md](docs/known-limitations.md) | 已知限制（at-least-once、不補推、單 process、驗證頁、token／網頁限制等） |
| [docs/development.md](docs/development.md) | 環境設置細節、服務啟動慣例、測試與 live smoke test |
