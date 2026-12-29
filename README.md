# 低價機票提醒 Bot（LINE + Telegram）

以自建爬蟲查來回機票的低價提醒 bot，支援 **Google Flights** 與 **Skyscanner** 兩個來源：Google Flights 預設以純 HTTP 搭配短命離線瀏覽器簽章取得完整 RPC 結果（簽章失效時以 Playwright 全頁 fallback）；Skyscanner 預設以純 HTTP（搜尋頁 session cookies＋`web-unified-search` radar create/poll，session 快取 10 分鐘）取得完整結果，被反爬擋下時刷新 session 重試一次，仍被擋才以 raw headless Chromium 全頁 fallback。每位使用者可在共用設定網頁的「機票來源」選擇要用 Skyscanner 或 Google Flights（選單第一項與預設為 Skyscanner）；`/explore-flights-price` HTTP API 使用系統預設來源 Skyscanner（與未設定個人來源者相同）。LINE 與 Telegram 的個人 1:1 聊天皆可使用：傳送 `/result` 立即查詢機票，透過聊天室按鈕開啟同一個單頁設定網頁調整來源、目的地、日期、航空公司限制、轉機次數上限與每日推播（含回傳筆數）；每日推播由每位使用者自行開啟並設定時間（預設關閉），於 config `timezone` 到點依個人「回傳筆數」設定（5／10／15／20／25，預設 5）推播最便宜前 N 筆，每則訊息最多 5 筆；其他查詢入口最多回傳 25 筆。查詢預設不限轉機次數（`max_stops` 未帶／空值＝不限航班），可用參數或設定頁下拉選單選「直飛」（0）、「最多轉機 1 次」（1）、「最多轉機 2 次」（2）；已移除「直飛無結果再查轉機」的雙重查詢，每次查詢只呼叫 provider 一次；結果列表與推播依實際去程轉機次數標示「轉機 N 次」（直飛不顯示）。設定頁目的地以「國家・機場名（代碼）」顯示完整名稱，清單收錄日本、韓國、泰國、中國（含港澳）、新加坡、越南、義大利、德國、法國、奧地利、捷克、英國、澳洲與美國共 142 個機場（亞洲僅留有定期客運直飛台灣的機場），可輸入國家、機場名稱或代碼搜尋；目的地欄位右側 X 可一鍵清空並展開機場清單、不 focus 輸入框。查詢預設**不限航空公司**，搜尋 Google Flights 回傳的全部航班；設定頁需勾選「僅限特定航空」才顯示航空公司選擇區並以所選清單限制查詢。限制查詢仍不帶 Google airline filter，抓回全部結果後在本地比對：行程任一段的行銷或承攬航空任一在所選清單內即接受（共享班號 A 行銷／B 承攬，選 A 或選 B 都可查到；承攬者不需在清單內）。限制與不限模式只要行程有共享段，都顯示行銷航空名稱與獨立 tag「承攬：承攬名稱」（空間不足時可只顯示「承攬」tag）；API 的 `airline` 只放行銷名稱並新增 `airline_tag`。航空公司對照表收錄亞洲（含中東／中亞／高加索／俄羅斯）、歐洲與北美主要航空公司與知名廉航共 129 家（僅供勾選與名稱顯示，不限制不限航空模式可搜尋的航空公司），下拉由獨立按鈕展開、開啟時不自動 focus 輸入框或彈出鍵盤。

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
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

`tests/test_web_logic.py` 與 `tests/test_web_settings_js.py` 會以本機 `node` 檢查前端純函式（`travelbot/web/logic.js`）與 `settings.js` 的草稿／套用／還原／toast／查詢防護／機票來源下拉（Google Flights／Skyscanner）／目的地完整名稱與代碼解析／「僅限特定航空」checkbox 與航空公司觸發列多選／datepicker 行為；`tests/test_settings_transfer_behavior.py` 以真 HTTP socket＋暫存 SQLite 驗證設定持久化（含不限航空 null、限制清單、`max_stops` 0／1／2／null、來源與每日推播回傳筆數 5／10／15／20／25）、單次 provider 呼叫計次、實際轉機次數 tag 與每日推播每位使用者筆數截取；`tests/test_store.py` 與 `tests/test_source_settings.py` 驗證舊個人航空公司清單一次性清除、v3 additive `user_search_settings.max_stops`／`source` 欄位與 `user_push_settings` 表遷移及舊資料保留、來源設定／路由／快取分離與文案；`tests/test_skyscanner_*` 覆蓋 Skyscanner 查詢／解析／純 HTTP／session 快取／fallback／log 機密；未安裝 Node 時該些測試會 skip。Google Flights 與 Skyscanner 真實網路呼叫不在 unit test（unit tests 使用 fake HTTP／fake signer／fake Playwright transport 與離線 fixtures，不需 Playwright 瀏覽器或網路）；需要時另跑 live smoke test `scripts/live_behavior_check.py`（Google Flights）與 `scripts/live_skyscanner_check.py`（Skyscanner 純 HTTP、跨查詢 session 重用、強制 raw Chromium fallback；需 Playwright Chromium 與可連網，可能受 Google 限流／驗證頁或 Skyscanner HUMAN Security 403／captcha 影響）。Google 簽章機制與 Skyscanner radar API／反爬皆為非官方頁面行為，可能改版或限流；純 HTTP 被拒時會自動嘗試一次 Playwright 全頁 fallback。固定日期／航線／航空公司庫存的 live 腳本不納入 repo，避免庫存／班表變動造成誤報；完整結果與航空公司／共享班號規則由 unit tests 與 fixtures 覆蓋。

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
