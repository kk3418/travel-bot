# 低價機票提醒 Bot（LINE + Telegram）

以 fast-flights 查 Google Flights 來回票價的低價提醒 bot：預設搜尋一條來回航線，LINE／Telegram 個人 1:1 聊天皆可使用（無 allowlist），並提供 token 保護的 HTTP JSON 查詢。每日推播由每位使用者自行以 `/notify HH:MM` 開啟（預設關閉），於 config `timezone` 到點推播最便宜前 20 筆。

## 功能總覽

- **單一來回日期查詢**：`date_start` 出發、`date_end` 回程；未設定時動態預設「明天出發、+7 天回程」。轉機最多 1 次；結果依總價排序取最便宜前 20 筆。
- **個人設定**：目的地、航空公司清單、出發／回程日期、每日推播時間，每位使用者獨立設定，存 SQLite、重啟保留；LINE 與 Telegram 皆用英文指令＋互動按鈕／日期選擇器。
- **每日推播**：每位開啟者自訂本地 HH:MM 到點執行；同條件共用一次搜尋與當日快取；服務未運行不補推、每人每日最多一次。
- **共用管線**：每日額度（`daily_search_limit`）與全域短時限流（`rate_limit`）為全體與所有入口共用；同日同條件快取命中不扣次。
- **HTTP 查詢**：`GET /explore-flights-price` 回傳與聊天 `/query` 同管線的 JSON（Bearer token 保護）。

## 本機啟動

需要 Python 3.10 以上。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
cp config.example.json config.json
cp .env.example .env
.venv/bin/python -m travelbot
# 預設監聽 127.0.0.1:8080；健康檢查 http://127.0.0.1:8080/health
```

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

fast-flights 真實網路呼叫不在 unit test；需要時另跑 live smoke test（`scripts/live_behavior_check.py`）。

## 文件

| 文件 | 內容 |
| --- | --- |
| [docs/overview.md](docs/overview.md) | 架構與資料流、查詢管線、快取／額度／限流模型 |
| [docs/line.md](docs/line.md) | LINE 行為：訊息組版、指令表、待填規則、日期選擇器、登記與 unfollow |
| [docs/telegram.md](docs/telegram.md) | Telegram 行為：long polling、指令與互動（含 inline 月曆）、呈現格式 |
| [docs/configuration.md](docs/configuration.md) | `config.json` 全欄位、`.env` 變數、已移除 key 與舊 allowlist 匯入 |
| [docs/http-api.md](docs/http-api.md) | `GET /explore-flights-price` 契約與 iPhone 捷徑設置 |
| [docs/known-limitations.md](docs/known-limitations.md) | 已知限制（at-least-once、不補推、單 process、驗證頁風險等） |
| [docs/development.md](docs/development.md) | 環境設置細節、服務啟動慣例、測試與 live smoke test |
