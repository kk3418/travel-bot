# 低價機票提醒 Bot（LINE + Telegram）

## 本機啟動

需要 Python 3.10 以上；爬蟲使用 Playwright Python 套件與其管理的 Chromium（純 HTTP 簽章程序與全頁 fallback 皆透過 Playwright 控制；預設不需另外安裝系統 Google Chrome，`TRAVEL_BOT_CHROME_PATH` 可選覆寫瀏覽器執行檔路徑）；執行 JS 邏輯測試另需 Node.js（僅測試用，非執行期依賴）。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
.venv/bin/python -m playwright install chromium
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
.venv/bin/python -m compileall -q travelbot tests scripts
.venv/bin/python -m pip check
```

Node.js 僅用於前端 JS 測試；其餘測試使用離線 fixtures 與 fake transport，不連外網。真連網 smoke tests 見 `scripts/live_behavior_check.py` 與 `scripts/live_skyscanner_check.py`（需 Playwright Chromium，可能受 Google／Skyscanner 反爬影響）。

## 文件

| 文件 | 內容 |
| --- | --- |
| [docs/overview.md](docs/overview.md) | 架構與資料流、查詢管線、快取／額度／限流模型 |
| [docs/line.md](docs/line.md) | LINE 行為：quick reply 按鈕、`/result`、`/help`、設定頁入口、登記與 unfollow |
| [docs/web-settings.md](docs/web-settings.md) | LINE＋Telegram 共用設定網頁、`/api/line-web/*` 契約、token 認證、草稿套用／還原／toast／datepicker／目的地完整名稱／「僅限特定航空」checkbox／航空公司觸發列與多選／推播行為 |
| [docs/telegram.md](docs/telegram.md) | Telegram 行為：long polling、`/result`／`/start`、inline 開啟設定按鈕、呈現格式 |
| [docs/configuration.md](docs/configuration.md) | `config.json` 全欄位、`.env` 變數（含必填 `PUBLIC_BASE_URL`）、個人設定與 token 儲存 |
| [docs/http-api.md](docs/http-api.md) | `GET /explore-flights-price` 契約與 iPhone 捷徑設置 |
| [docs/known-limitations.md](docs/known-limitations.md) | 已知限制（at-least-once、不補推、單 process、驗證頁、token／網頁限制等） |
| [docs/development.md](docs/development.md) | 環境設置細節、服務啟動慣例、測試與 live smoke test |
