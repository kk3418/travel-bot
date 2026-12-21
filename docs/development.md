# 開發

## 環境設置

需要 Python 3.10 以上。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
cp config.example.json config.json
cp .env.example .env
```

- 既有 `config.json` 若含已移除的 `schedule`／`daily_at`、`trip_days`、`date_start`／`date_end` 欄位需先移除，否則啟動失敗（完整清單見 `configuration.md`）。
- 服務以單一 uvicorn process 運行（快取與查詢鎖在記憶體，不要多 worker）：

```sh
TRAVEL_BOT_CONFIG=/Users/chao/travel-bot/config.json nohup .venv/bin/python -m travelbot >> /Users/chao/travel-bot/travelbot.log 2>&1 &
```

預設監聽 `127.0.0.1:8080`；健康檢查 `http://127.0.0.1:8080/health`。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

- 測試一律使用 fake transport／mock HTTP，不送真 LINE／Telegram 訊息、不呼叫真 Google Flights。
- fast-flights 真實網路呼叫不在 unit test；需要時另跑 live smoke test：

```sh
.venv/bin/python scripts/live_behavior_check.py
```

此腳本建立暫存 config 與 SQLite、以動態預設日期跑一次每日搜尋、檢查記錄的 LINE payload（最多 4 則、每則最多 5 筆、最多 20 筆）與同日快取（不送真 LINE 訊息），並以真 HTTP socket 驗證 `GET /explore-flights-price`。
