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
- `tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 會用 `node` 執行 `travelbot/web/logic.js` 的純函式檢查與 `settings.js` 的 DOM-stub 行為測試（草稿／整表套用／還原／toast／查詢防護／「僅限特定航空」checkbox 與航空公司多選／轉機次數上限下拉選單（不限／直飛／最多 1 次／最多 2 次）／每日推播回傳筆數下拉選單（5／10／15／20／25 筆）／datepicker／推播鍵盤，Node 僅測試用，未安裝時該些項 skip）；其餘 Python 測試不需 Node。`tests/test_store.py` 另驗證舊 v3 DB 首次開啟時一次性清除 `user_airline_settings`、v3 additive 新增 `user_search_settings.max_stops` 欄位與 `user_push_settings` 表保留舊資料、schema version 維持 3、重啟不重清。
- Google Flights 真實網路呼叫不在 unit test；需要時另跑 live smoke tests（腳本內暫存設定的 `PUBLIC_BASE_URL` 已自帶，不需正式 `.env`；需本機 Chrome 與可連網，可能受 Google 限流／驗證頁影響，遇阻擋會明確報錯）：

```sh
.venv/bin/python scripts/live_behavior_check.py
```

此腳本建立暫存 config 與 SQLite、以動態預設日期跑一次每日搜尋、檢查記錄的 LINE payload（每日推播預設回傳筆數 5＝1 則最多 5 筆；quick reply 2 顆；其他入口上限 25 筆）與同日快取（不送真 LINE 訊息），並以真 HTTP socket 驗證 `GET /explore-flights-price`。

完整結果、航空公司限制與共享班號規則不使用固定日期／航線的 live 腳本：Google Flights 的庫存、班表與票價會變，寫死航線／日期／航空公司或特定共享班號的 live 檢查會頻繁誤報；腳本另寫一套 DOM／payload 比對也容易和產品 parser 漂移。這些規則由 unit tests（fake CDP／fake transport、captured fixtures）覆蓋；live smoke 只保留使用動態日期的 `scripts/live_behavior_check.py`。若需要手動對照 Google Flights 完整結果或特定航線，使用當時擷取的 fixtures／一次性本機查詢，不將固定案例腳本納入 repo。

新爬蟲需要本機 Google Chrome（不需新 Python／Node 套件）；`pyproject.toml` 已移除 `fast-flights`、`primp`、`protobuf`；部署更新後執行 `pip install -e .`（可選 `pip uninstall fast-flights primp protobuf` 清除舊套件），DB schema 維持 v3，additive 新增 `user_search_settings.max_stops` 欄位與 `user_push_settings` 表（既有資料保留、`result_limit` 預設 5）；不變更 config／`.env`。
