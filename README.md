# 低價機票提醒 Bot（LINE + Telegram）

以 fast-flights 查 Google Flights 來回票價的低價提醒 bot：預設搜尋一條來回航線，LINE／Telegram 個人 1:1 聊天皆可使用（無 allowlist），並提供 token 保護的 HTTP JSON 查詢。LINE 的個人設定透過 LINE 訊息按鈕開啟的單頁網頁完成（目的地、日期、航空公司、每日推播與查詢）；Telegram 維持原本的英文指令與互動設定。每日推播由每位使用者自行開啟／設定時間（預設關閉），於 config `timezone` 到點推播最便宜前 20 筆。

## 功能總覽

- **單一來回日期查詢**：`date_start` 出發、`date_end` 回程；未設定時動態預設「明天出發、+7 天回程」。轉機最多 1 次；結果依總價排序取最便宜前 20 筆。
- **LINE 設定網頁**：`GET /line/settings` 單頁網頁（由 LINE quick reply「設定」按鈕或桌面版 `/help` Flex 按鈕開啟）集中設定目的地（可輸入搜尋的東亞／東南亞＋義大利機場清單）、出發／回程日期下拉（今天起 180 天／出發日起 30 天，仍可直接設定既有有效日期）、航空公司多選（內建中英文名稱對照，支援新增 2 碼與重設）、每日推播時間與重設個人設定，並可立即查詢列出結果；變更即時儲存。
- **LINE 認證**：LINE 訊息按鈕附 10 分鐘一次性短效 token，開啟網頁時換發 7 天可重複使用長效 token，供新的 `/api/line-web/*` API 使用；短效／長效 token 只存 SHA-256 雜湊，與既有 `HTTP_QUERY_TOKEN` 完全分離。
- **LINE 聊天室**：quick reply 只保留「立即查詢」（`/query`）與「設定」2 顆按鈕；`/help` 保留為桌面版設定入口（回傳含「開啟設定」URI 按鈕的 Flex 訊息）。原設定類指令（`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`）與日期選擇器／待填流程已移除。
- **Telegram**：全部指令、選單、鍵盤、日期流程與文案維持不變（含 `/query`、`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`、`/start`）。
- **個人設定**：目的地、航空公司清單、出發／回程日期、每日推播時間，每位使用者獨立設定，存 SQLite、重啟保留。
- **每日推播**：每位開啟者自訂本地 HH:MM 到點執行；同條件共用一次搜尋與當日快取；服務未運行不補推、每人每日最多一次。
- **共用管線**：每日額度（`daily_search_limit`）與全域短時限流（`rate_limit`）為全體與所有入口（LINE／Telegram／設定網頁／HTTP API）共用；同日同條件快取命中不扣次。
- **HTTP 查詢**：`GET /explore-flights-price` 回傳與聊天 `/query` 同管線的 JSON（既有 Bearer `HTTP_QUERY_TOKEN` 保護，契約不變）。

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

`PUBLIC_BASE_URL` 為必填且必須是合法的 `https://` 根網址；缺少或非法時程式啟動失敗並回明確錯誤。LINE 訊息中的設定頁連結使用 `{PUBLIC_BASE_URL}/line/settings#token=...`（短效 token 在 fragment，不進 access log）。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

`tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 會以本機 `node` 檢查前端純函式（`travelbot/web/logic.js`）與 `settings.js` 的置換／表單／儲存佇列行為；未安裝 Node 時該些測試會 skip。fast-flights 真實網路呼叫不在 unit test；需要時另跑 live smoke test（`scripts/live_behavior_check.py`，會自行以暫存設定與 SQLite 執行，需可連網）。

## 文件

| 文件 | 內容 |
| --- | --- |
| [docs/overview.md](docs/overview.md) | 架構與資料流、查詢管線、快取／額度／限流模型 |
| [docs/line.md](docs/line.md) | LINE 行為：quick reply 2 顆按鈕、`/query`、`/help` 桌面入口、舊指令與 postback 忽略、登記與 unfollow |
| [docs/web-settings.md](docs/web-settings.md) | LINE 設定網頁、`/api/line-web/*` 契約、短效換長效 token 流程、日期／目的地／航空／推播／重設行為 |
| [docs/telegram.md](docs/telegram.md) | Telegram 行為：long polling、指令與互動（含 inline 月曆）、呈現格式 |
| [docs/configuration.md](docs/configuration.md) | `config.json` 全欄位、`.env` 變數（含必填 `PUBLIC_BASE_URL`）、已移除 key 與舊 allowlist 匯入 |
| [docs/http-api.md](docs/http-api.md) | 既有 `GET /explore-flights-price` 契約與 iPhone 捷徑設置 |
| [docs/known-limitations.md](docs/known-limitations.md) | 已知限制（at-least-once、不補推、單 process、驗證頁、token／網頁限制等） |
| [docs/development.md](docs/development.md) | 環境設置細節、服務啟動慣例、測試與 live smoke test |
