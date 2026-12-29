# 開發

## 環境設置

安裝步驟與啟動指令見 `README.md`（Python 3.10+、Playwright Chromium、`config.json`／`.env`）。補充：

- Linux 若缺系統共享函式庫，改執行 `.venv/bin/python -m playwright install --with-deps chromium`。
- 純 HTTP 簽章路徑需要短命 raw headless 瀏覽器 subprocess 離線執行 Google 的 `ridgeslice` VM（啟動參數含 `--use-mock-keychain`，避免 macOS 每次啟動讀 Keychain）；以 `connect_over_cdp` 控制 raw 啟動的瀏覽器，避免 `playwright.chromium.launch` 預設 headless-shell 的 automation 指紋。`TRAVEL_BOT_CHROME_PATH` 未設定或無效時，優先用 Playwright `chromium.executable_path`，再 fallback 系統 Chrome／Chromium。
- 服務以單一 uvicorn process 運行（快取與查詢鎖在記憶體，不要多 worker）：

```sh
TRAVEL_BOT_CONFIG=config.json nohup .venv/bin/python -m travelbot >> travelbot.log 2>&1 &
```

預設監聽 `127.0.0.1:8080`；健康檢查 `http://127.0.0.1:8080/health`。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests scripts
.venv/bin/python -m pip check
node --check travelbot/web/settings.js && node --check travelbot/web/logic.js
```

- 測試一律使用離線 fixtures、fake HTTP／fake signer／fake Playwright transport，不送真 LINE／Telegram 訊息、不呼叫真 Google Flights／Skyscanner、不啟動真瀏覽器。
- `tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 用 `node` 執行 `travelbot/web/logic.js` 純函式檢查與 `settings.js` 的 DOM-stub 行為測試；Node 僅測試用，未安裝時該些項 skip，其餘 Python 測試不需 Node。
- 真實網路呼叫不在 unit test；需要時另跑 live smoke（需 Playwright Chromium 與可連網，可能受 Google 限流／驗證頁或 Skyscanner HUMAN Security 403／captcha 影響，遇阻擋會如實標記無法驗證、不偽稱通過）：

```sh
.venv/bin/python scripts/live_behavior_check.py
.venv/bin/python scripts/live_skyscanner_check.py
```

- `live_behavior_check.py` 建立暫存 config 與 SQLite（不需正式 `.env`）、以動態預設日期跑一次每日搜尋、檢查記錄的 LINE payload 與同日快取（不送真訊息），並以真 HTTP socket 驗證 `GET /explore-flights-price`。
- `live_skyscanner_check.py` 以暫存環境驗證 Skyscanner 純 HTTP 完整結果、跨查詢 session 重用、強制 blocked 後 raw Chromium fallback。
- live 腳本只用動態日期：Google／Skyscanner 的庫存、班表與票價會變，寫死航線／日期／航空公司的 live 檢查會頻繁誤報；固定案例一律放離線 fixtures／unit test，不將固定案例腳本納入 repo。
