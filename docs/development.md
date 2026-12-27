# 開發

## 環境設置

需要 Python 3.10 以上與本機 Google Chrome（爬蟲以 headless Chrome 執行，macOS 預設 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`，可用 `TRAVEL_BOT_CHROME_PATH` 覆寫）。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
cp config.example.json config.json
cp .env.example .env
```

- `config.json` 使用 `config.example.json` 的欄位格式；不受支援的欄位會造成啟動失敗（見 `configuration.md`）。
- `.env` 的 `PUBLIC_BASE_URL` 為必填：合法 `https://` 根網址（例如 ngrok reserved domain），缺少或非法時啟動失敗；修改 `.env` 後重新啟動服務。
- 服務以單一 uvicorn process 運行（快取與查詢鎖在記憶體，不要多 worker）：

```sh
TRAVEL_BOT_CONFIG=config.json nohup .venv/bin/python -m travelbot >> travelbot.log 2>&1 &
```

預設監聽 `127.0.0.1:8080`；健康檢查 `http://127.0.0.1:8080/health`。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

- 測試一律使用 fake transport／fake CDP／mock HTTP，不送真 LINE／Telegram 訊息、不呼叫真 Google Flights、不啟動 Chrome。
- `tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 會用 `node` 執行 `travelbot/web/logic.js` 的純函式檢查與 `settings.js` 的 DOM-stub 行為測試（草稿／整表套用／還原／toast／查詢防護／「僅限特定航空」checkbox 與航空公司多選／datepicker／推播鍵盤，Node 僅測試用，未安裝時該些項 skip）；其餘 Python 測試不需 Node。`tests/test_store.py` 另驗證舊 v3 DB 首次開啟時一次性清除 `user_airline_settings`、其他資料與 schema version 不變、重啟不重清。
- Google Flights 真實網路呼叫不在 unit test；需要時另跑 live smoke tests（腳本內暫存設定的 `PUBLIC_BASE_URL` 已自帶，不需正式 `.env`；需本機 Chrome 與可連網，可能受 Google 限流／驗證頁影響，遇阻擋會明確報錯）：

```sh
.venv/bin/python scripts/live_behavior_check.py
```

此腳本建立暫存 config 與 SQLite、以動態預設日期跑一次每日搜尋、檢查記錄的 LINE payload（最多 4 則、每則最多 5 筆、最多 20 筆；quick reply 2 顆）與同日快取（不送真 LINE 訊息），並以真 HTTP socket 驗證 `GET /explore-flights-price`。

新爬蟲完整結果驗證（需 Chrome＋連網；重現 TPE→FCO／TPE→MXP 2027-07-05～15、`max_stops=1`、不限航空，確認 headless Chrome 載入完整頁面（含「查看更多航班」）並擷取 RPC 回應、含 CI／DE 以外航空公司、最便宜排序正確，並印出頁面結果數與最便宜航班供與 Google Flights 頁面對照；若 Google 限流會明確報錯）：

```sh
PYTHONPATH=. .venv/bin/python scripts/live_google_flights_results_check.py
```

多航空公司聯營（`MULTI`）與共享班號（行銷／承攬）在限制與不限模式下的顯示，以及「查詢不帶 Google airline filter、本地以任一段行銷或承攬任一符合篩選」規則，可用獨立的真 Google Flights 腳本驗證（需連網，涵蓋 FCO／MXP／CDG／JFK／LAX、NH 行銷／BR 承攬案例、只選承攬 BR 仍接受 NH 行銷／BR 承攬、只選無關 ZZ 全部拒絕與 `airline_tag` 檢查；不帶航空公司 filter 的不限模式另由 unit tests／`scripts/live_behavior_check.py` 覆蓋）：

```sh
PYTHONPATH=. .venv/bin/python scripts/live_google_flights_multi_check.py
```

新爬蟲需要本機 Google Chrome（不需新 Python／Node 套件）；`pyproject.toml` 已移除 `fast-flights`、`primp`、`protobuf`；部署更新後執行 `pip install -e .`（可選 `pip uninstall fast-flights primp protobuf` 清除舊套件），不變更 DB schema／config／`.env`。
