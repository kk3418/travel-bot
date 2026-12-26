# 架構總覽

## 服務組成

- **FastAPI（`travelbot/api.py`）**：單一 process 監聽 `127.0.0.1:8080`（可用 `HOST`／`PORT` 覆寫），提供：
  - `GET /health` 健康檢查；
  - LINE webhook（簽名驗證）；
  - LINE／Telegram 共用設定單頁 `GET /line/settings` 與 `/api/line-web/*` JSON API（短效換 1 天長效 token、整表原子儲存、讀取設定、查詢，見 `web-settings.md`）；
  - 以 `HTTP_QUERY_TOKEN` 保護的 `GET /explore-flights-price` JSON 查詢（見 `http-api.md`）。
- **APScheduler（`travelbot/scheduler.py`）**：每分鐘 tick，把「每日推播已開啟（每位使用者在共用設定網頁開啟）、到點（config `timezone` 的本地 HH:MM）且仍在登記名單」的使用者分組推播；服務在該分鐘未運行或時間已過**不補推**，每人每日最多一次。
- **Telegram long poller（`travelbot/bot/telegram.py`）**：`TELEGRAM_BOT_TOKEN` 空白＝停用；HTTP read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）。
- **SQLite（`travelbot/store.py`）**：所有持久狀態存單一檔案（config `state_file`）。

## 查詢管線

`criteria → plan → provider → outcome → compose`

1. **criteria（`criteria.py`）**：合併個人設定與 config／當日動態預設，產生有效條件（目的地、出發日、回程日、航空公司限制清單；預設不限航空，只有勾選「僅限特定航空」才有非空限制清單）。
2. **plan（`pricing.py`）**：驗證後交給 provider。
3. **provider（`fast_flights_provider.py`）**：以 fast-flights 查 Google Flights 來回票價；先以去回程 `max_stops=0` 只查直飛（parser 只接受單段），重試延遲加入隨機 jitter（基準 × U(2/3, 4/3)），只降低固定節奏特徵，不保證避免驗證頁或限流。
4. **outcome（`service.py`）**：依總價排序取最便宜前 20 筆；查價異常或無法解析的航班／日期靜默不顯示。第一次查詢若為 `no_results`（含限制航空公司後 0 筆）才再以去回程 `max_stops=1` 查一次；第二次結果一律標記 `stops=1`（轉機一次，可能去程或回程轉機）。第一次 `error` 不 fallback。預設不限航空時不帶航空公司 filter、接受所有結構合法行程（含 129 家對照表外航空公司與聯營行程）。限制模式（`airlines` 非空）以**行銷航空**比對：Google airline filter 以行銷航空為準，parser 從原始 Google 回應解析每段行銷班號（segment `[15]`；無 `[15]` 時行銷＝承攬）與承攬班號（segment `[22]`）；所有段行銷航空都在所選清單內才接受，承攬不代表清單要求、不因缺 metadata 而略過，只選承攬者不接受他航空行銷班號，任一段行銷／承攬無法辨識即 fail-closed 略過。共享班號（承攬不在該段行銷集合內）顯示「行銷名稱（承攬：共享段承攬名稱，依航段順序去重以「、」分隔）」，`airline_code` 為第一段第一個有效行銷代碼；無共享段與不限模式維持既有顯示。
5. **compose（`bot/line.py`／`bot/telegram.py`／`web_api.py`）**：LINE 每則 Flex carousel 最多 5 筆、Telegram 每則訊息最多 5 筆，超過拆成多則，最多 4 則共 20 筆；`stops=1` 的 offer 在 LINE Flex bubble 顯示「轉機 1 次」小標籤、Telegram 標題加 `<code>轉機 1 次</code>`、設定頁結果卡片顯示「轉機 1 次」tag，`stops=0` 直飛不顯示；全部查詢失敗時 `/result` 回錯誤訊息、每日推播不送、API 回 `status=error`。設定網頁查詢直接回結構化 JSON（最多 20 筆），不送聊天訊息。

轉機限制：第一次只查直飛，查無結果才 fallback 查最多 1 次轉機（去程與回程皆同）；fast-flights parser 的直接查詢只接受 1 段（只驗證去程 segments，回程依賴 Google 遵守 `max_stops=0`），轉機 fallback 以 1 或 2 段行程為支援範圍。

## 日期語意

- **單一來回日期**：`date_start` 是出發日、`date_end` 是回程日，一次只查這一組日期；沒有旅遊天數與搜尋區間限制。
- 未設定個人日期時預設「明天出發、回程＝出發 +7 天（含頭尾 8 天）」，隨本地當日動態重算。
- 已設定的固定日期跨日後若出發日早於今天，自動順延至明天起並維持相同天數（寫回個人設定）。
- 出發日必須是今天或之後，回程日不得早於出發日（同日允許）；API 與 criteria 均無上限，網頁 datepicker 只以今天／出發日為 `min`，不設上限。

## 多使用者模型

- 任何個人 1:1 聊天使用者加入或互動即可使用；無 allowlist。
- LINE 與 Telegram 的個人設定都由共用設定網頁編輯（網頁 API 以換發的 **1 天**長效 token 驗證，短效 token 10 分鐘一次性、存 SHA-256 雜湊；長效 token 有效期為簽發後 24 小時）。個人設定（目的地、航空公司限制（可為不限）、出發／回程日期、每日推播）存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），重啟後保留；未設定欄位 fallback 到 config 或當日動態預設（航空公司未設定＝不限）。
- 設定網頁的機場清單與航空公司名稱對照表（129 家，僅供勾選與顯示名稱，不限制不限航空模式可搜尋的航空公司）為 repo 內靜態資料（`travelbot/web_data.py`）；`PUBLIC_BASE_URL` 必填用於組 LINE／Telegram 設定頁連結（見 `configuration.md`）。
- 每日推播依每位使用者的完整有效條件分組；相同組合共用一次搜尋、carousel 與當日快取，不同組合各自搜尋、各自計入每日額度。
- 每日推播計入短時限流事件但不會被短時限流阻擋；`/result` 立即查詢不受推播開關影響。

## 快取／額度／限流模型

- **當日快取**：同日同條件第一次有結果後快取在**單一 process 記憶體**，後續查詢不呼叫 provider、不扣次數；只有成功結果進快取（`error`／`no_results` 不快取）；fallback 成功的結果也以原條件進快取。
- **每日額度（`daily_search_limit`）**：每日實際呼叫 Google Flights 上限，全體使用者與所有入口（LINE／Telegram 聊天、共用設定網頁、每日推播、HTTP API）共用；每次 provider 呼叫（含直飛無結果後 fallback 的第二次）各 claim 1 次，claim 在呼叫 provider 前計次（provider 失敗仍計 1 次）。若 fallback 前額度已用盡，回 `quota_exhausted`（不呼叫第二次 provider）。
- **短時限流（`rate_limit`）**：全域滑動視窗，只計實際呼叫 provider 的搜尋（含 fallback 第二次）；快取命中不受限流影響；與每日額度同時觸發時，每日額度用盡優先。每日推播沿用 `enforce_rate_limit=False`：fallback 的第二次仍會寫入限流事件，但不會因短時限流被擋（只受每日額度限制）；即時查詢／網頁／HTTP API 的第二次若被短時限流擋下回 `rate_limited`。

## SQLite tables 職責

個人設定、航空公司限制 override（舊資料列的個人清單於新版首次啟動一次性清除，改為預設不限）、每日推播設定、每人每日已推播狀態、登記名單、短時搜尋事件與 LINE／Telegram 共用設定網頁短效／長效 token 雜湊存在 SQLite（key 為 `channel:user_id`）；schema 策略與資料表細節見 `configuration.md`，運作限制見 `known-limitations.md`。
