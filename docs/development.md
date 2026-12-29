# 開發

## 環境設置

需要 Python 3.10 以上與 Playwright Python 套件（`pyproject.toml` 依賴，使用 Playwright 管理的 Chromium；預設不需系統 Google Chrome，仍可用可選環境變數 `TRAVEL_BOT_CHROME_PATH` 覆寫瀏覽器執行檔）。安裝後需下載 Chromium：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
.venv/bin/python -m playwright install chromium
cp config.example.json config.json
cp .env.example .env
```

- Linux 若缺系統共享函式庫，可改執行 `.venv/bin/python -m playwright install --with-deps chromium`。
- 純 HTTP 簽章路徑需要短命 raw headless 瀏覽器 subprocess 離線執行 Google 頁面的 `ridgeslice` challenge VM（不載入 Google 完整搜尋頁；啟動參數含 `--use-mock-keychain`，避免 macOS 每次啟動都讀取 Keychain／Chrome Safe Storage）；簽章失敗或被拒（HTTP 200 `ErrorResponse` code 13）時先刷新簽章重試純 HTTP 一次，仍失敗才以 Playwright 全頁 fallback（Playwright `connect_over_cdp` 控制 raw 啟動的瀏覽器，避免 `playwright.chromium.launch` 預設 headless-shell 的 automation 指紋）。`TRAVEL_BOT_CHROME_PATH` 若未設定或無效，會優先使用 Playwright `chromium.executable_path`，再 fallback 系統 Chrome／Chromium。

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

- 測試一律使用 fake HTTP／fake signer／fake Playwright transport／mock HTTP，不送真 LINE／Telegram 訊息、不呼叫真 Google Flights／Skyscanner、不啟動 Playwright 瀏覽器。
- `tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 會用 `node` 執行 `travelbot/web/logic.js` 的純函式檢查與 `settings.js` 的 DOM-stub 行為測試（草稿／整表套用／還原／toast／查詢防護／機票來源下拉（Skyscanner／Google Flights，Skyscanner 第一項與預設）／「僅限特定航空」checkbox 與航空公司多選／轉機次數上限下拉選單（不限／直飛／最多 1 次／最多 2 次）／回傳筆數下拉選單（位於機票來源下方，5／10／15／20／25 筆）／datepicker／推播鍵盤，Node 僅測試用，未安裝時該些項 skip）；其餘 Python 測試不需 Node。`tests/test_store.py` 與 `tests/test_source_settings.py` 另驗證舊 v3 DB 首次開啟時一次性清除 `user_airline_settings`、v3 additive 新增 `user_search_settings.max_stops`／`source` 欄位與 `user_push_settings` 表保留舊資料、schema version 維持 3、重啟不重清、來源設定／路由／快取分離與文案；`tests/test_skyscanner_provider.py`／`test_skyscanner_transport.py`／`test_skyscanner_browser.py` 覆蓋 Skyscanner 查詢／parser／純 HTTP／session 快取／fallback／log 機密。
- Google Flights 與 Skyscanner 真實網路呼叫不在 unit test；需要時另跑 live smoke tests（腳本內暫存設定不需正式 `.env`；需 Playwright Chromium 與可連網，可能受 Google 限流／驗證頁或 Skyscanner HUMAN Security 403／captcha 影響，遇阻擋會明確報錯）：

```sh
.venv/bin/python scripts/live_behavior_check.py
.venv/bin/python scripts/live_skyscanner_check.py
```

`scripts/live_skyscanner_check.py` 以暫存 SQLite／config 驗證 Skyscanner 純 HTTP 完整結果、跨查詢 session 重用、強制純 HTTP blocked 後 raw Chromium fallback（不送真 LINE／Telegram；遇 Skyscanner 403／captcha／限流如實標記無法驗證）。

Skyscanner fallback 與 Google 共用 raw headless Chromium 啟動（`--use-mock-keychain`、`connect_over_cdp`、桌面 UA CDP override）；若被反爬擋下，本服務不繞 captcha，只刷新純 HTTP 一次、最多一次 fallback，仍失敗回可重試 error。來源選擇（`google`／`skyscanner`）存於 `user_search_settings.source`，v3 additive nullable 欄位，部署不需 bump schema 或改 config／`.env`。

此腳本建立暫存 config 與 SQLite、以動態預設日期跑一次每日搜尋、檢查記錄的 LINE payload（每日推播與個人查詢預設回傳筆數 5＝1 則最多 5 筆；quick reply 2 顆；HTTP API 上限 25 筆）與同日快取（不送真 LINE 訊息），並以真 HTTP socket 驗證 `GET /explore-flights-price`。

完整結果、航空公司限制與共享班號規則不使用固定日期／航線的 live 腳本：Google Flights 的庫存、班表與票價會變，寫死航線／日期／航空公司或特定共享班號的 live 檢查會頻繁誤報；腳本另寫一套 DOM／payload 比對也容易和產品 parser 漂移。這些規則由 unit tests（fake HTTP／fake signer／fake Playwright transport、captured fixtures）覆蓋；live smoke 只保留使用動態日期的 `scripts/live_behavior_check.py`。固定案例（例如 TPE→FCO／MXP 2027-07-05～15）僅放離線 fixtures／unit test；live 驗證以動態日期確認純 HTTP 簽章路徑可取得 `status=ok` 與完整多航空公司／轉機結果，或同查詢對照純 HTTP 與 fallback 結果；遇 Google 驗證頁／限流如實記錄「無法驗證」，不偽稱通過。若需要手動對照 Google Flights 完整結果或特定航線，使用當時擷取的 fixtures／一次性本機查詢，不將固定案例腳本納入 repo。

新爬蟲以 Playwright（`playwright>=1.50,<2`）取代原本自製 CDP + 系統 Chrome，並以純 HTTP 簽章路徑為主：`pyproject.toml` 已移除 `fast-flights`、`primp`、`protobuf`，新增 `playwright`；部署更新後執行 `pip install -e .` 與 `python -m playwright install chromium`（可選 `pip uninstall fast-flights primp protobuf` 清除舊套件），DB schema 維持 v3，additive 新增 `user_search_settings.max_stops` 欄位與 `user_push_settings` 表（既有資料保留、個人回傳筆數 `result_limit` 預設 5，套用每日推播與所有個人查詢）；不變更 config 必填欄位／`.env` 必填欄位（`TRAVEL_BOT_CHROME_PATH` 仍為可選覆寫）。
