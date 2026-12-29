# 架構總覽

## 服務組成

- **FastAPI（`travelbot/api.py`）**：單一 process 監聽 `127.0.0.1:8080`（可用 `HOST`／`PORT` 覆寫），提供：
  - `GET /health` 健康檢查；
  - LINE webhook（簽名驗證）；
  - LINE／Telegram 共用設定單頁 `GET /line/settings` 與 `/api/line-web/*` JSON API（見 `web-settings.md`）；
  - 以 `HTTP_QUERY_TOKEN` 保護的 `GET /explore-flights-price` JSON 查詢（見 `http-api.md`）。
- **APScheduler（`travelbot/scheduler.py`）**：每分鐘 tick，把「每日推播已開啟、到點（config `timezone` 的本地 HH:MM）且仍在登記名單」的使用者分組推播；去重以 `(使用者, 當地日期, 時刻)` slot 計——同一 slot 只推一次，但改設定到今天稍後的時刻會再推，當天次數不設上限；服務在該分鐘未運行或時間已過**不補推**。
- **Telegram long poller（`travelbot/bot/telegram.py`）**：`TELEGRAM_BOT_TOKEN` 空白＝停用；HTTP read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）。
- **SQLite（`travelbot/store.py`）**：所有持久狀態存單一檔案（config `state_file`）。

## 查詢管線

`criteria → plan → provider → outcome → compose`

1. **criteria（`criteria.py`）**：合併個人設定與 config／當日動態預設，產生有效條件：目的地、出發日、回程日、航空公司限制清單（未設定＝不限）、轉機次數上限 `max_stops`（`None`＝不限、`0`＝直飛、`1`／`2`＝最多轉機 1／2 次）、來源 `source`（`"skyscanner"` 預設／`"google"`，存 `user_search_settings.source`，NULL＝預設 Skyscanner）。`/explore-flights-price` 無個人設定，使用系統預設來源。cache key 與每日推播分組都含 `source` 與 `max_stops`。
2. **plan（`pricing.py`）**：驗證後交給 provider router。
3. **provider（`provider.py` `RoutingFlightProvider`）**：依 `criteria.source` 路由到 Google Flights 或 Skyscanner provider；兩者皆以「純 HTTP 為主＋最多一次 raw headless Chromium（Playwright `connect_over_cdp`）全頁 fallback」取得完整結果，輸出同一 `FlightOffer` 契約（`source` 分別為 `Google Flights`／`Skyscanner`）。共通原則：每次 provider 搜尋只記 1 次限流事件；重試延遲帶隨機 jitter；任一批次失敗整次 error、不輸出部分結果；`error`／驗證頁／非 200／malformed 為可重試 error、不誤判 `no_results`；Playwright import 為 lazy。
   - **Google Flights（`google_flights_provider.py`／`google_flights_signing.py`／`google_flights_browser.py`）**：`google_flights_query.py` 自行編碼 `tfs`（`max_stops` 編進去回程兩腿；`None` 不帶欄位）。純 HTTP 路徑：`httpx` GET 搜尋頁（桌面 Chrome UA、zh-TW／TWD）→ 解析 `WIZ_global_data`（f.sid／bl／ridgeslice challenge）與 `ds:1` token（頁面 session 快取 10 分鐘）→ `x-goog-batchexecute-bgr` 簽章由短命 raw Chromium subprocess 在 route 攔截的離線頁面跑 `ridgeslice` VM 產生（約 1.1 秒；簽章綁定 `f.req`，相同 `(f.sid, sha256(f.req))` 快取 10 分鐘）→ 純 HTTP POST `GetShoppingResults` 取 initial＋load-more 批次（最多 6 個有新增行程的批次；已有有效批次後收到 `wrb.fr null [9]` 或去重後無新行程即正常終止；首次 load-more 即 `[9]` 保守視為 error）。`no_results` 只依結構化資料判定（`ds:1` `data:null`／`errorHasStatus`／payload 空），不以 HTML 關鍵字。簽章被拒（HTTP 200 `ErrorResponse` code 13）或產生失敗→刷新簽章重試純 HTTP 一次→仍失敗才全頁 fallback 一次（載入 `query.url()`、按「查看更多航班」到按鈕消失、擷取全部 `GetShoppingResults` 回應）；其他錯誤不 fallback。parser 對每個 RPC response 只取最後一個含 items 的 streaming payload（metadata 跨 frame 合併），跨 response 合併去重；以實際去程 segments 計算 `stops` 並在 `max_stops` 非 None 時本地過濾；`_search_date` 以 `per_request_timeout_seconds` 做跨 attempt 整體 deadline。簽章 VM、RPC 格式、streaming frame、頁面 DOM 與 `tfs` 皆非官方契約，可能改版失效。
   - **Skyscanner（`skyscanner_provider.py`／`skyscanner_transport.py`／`skyscanner_browser.py`）**：固定 1 成人、經濟艙、zh-TW／TWD／TW 來回；booking URL 為 Skyscanner 搜尋頁（非深連結）。純 HTTP 路徑：GET 搜尋頁取 session cookies／airport `entityId`／`viewId`（快取 10 分鐘，缺 entityId 時補抓並 merge）→ POST `/g/radar/api/v2/web-unified-search/` → 每 1 秒 poll 至 `context.status=="complete"`（response 完整取代前一版；`complete` 且 `itineraries.results=[]` 才是 `no_results`，絕不輸出 partial）。HUMAN Security／PerimeterX 回 403 `blocked`／captcha 時：清 session 重新 GET＋純 HTTP 重試一次→仍 blocked 才以剩餘 deadline 跑一次全頁 fallback（攔截 `web-unified-search` 回應；**不繞 captcha**，失敗即停止）；非 blocked 錯誤由 `max_attempts=2`＋jitter 重試，整體 deadline 預設 45 秒。解析：只讀 `itineraries.results[]`，`price.raw` 以 `Decimal` `ROUND_CEILING` 轉整數 TWD（顯式 currency 非 TWD 略過）、恰 2 legs（機場以 `displayCode` 比對）、略過 `isSelfTransfer`；保留去程與回程的起降時間／時長（供三管道顯示回程時間；Google payload 無回程時間，回程欄位為空）；主要航空＝去程第一段 `marketingCarrier`，共享 tag 只列去程 operating≠marketing 者；航空公司限制只看去程行銷／承攬，`max_stops` 去回程都套用；同去程同價但回程不同的行程沿用既有去重規則只留第一筆，回程以第一筆時間顯示。radar API／反爬規則非官方契約；log 不記 cookies／sessionId／body。
4. **outcome（`service.py`）**：依總價排序取最便宜前 25 筆；查價異常或無法解析的項目靜默不顯示。每次 cache miss 只以有效 `max_stops` 呼叫 provider 一次（無直飛→轉機 fallback）；`no_results`／`error` 不快取。**航空公司比對與共享班號規則（canonical，各文件引用此處）**：不限與限制模式都不帶 Google airline filter（抓回完整結果再本地篩選）；parser 解析每段行銷班號（segment `[15]`；無 `[15]` 時行銷＝承攬）與承攬班號（segment `[22]`）。不限模式接受所有結構合法行程（含 129 家對照表外航空、聯營；raw malformed 時沿用最佳可得承攬端名稱、`airline_tag=""`，完全無識別仍略過）。限制模式以**行銷或承攬任一符合且任一段符合即收**：任一段的任一行銷或承攬代碼在所選清單內即接受（承攬不需在清單或對照表；只選承攬 B 也接受 A 行銷／B 承攬），所有段皆無符合才拒絕；任一段 raw malformed 仍 fail-closed 略過；legacy 無 raw 資料時可見代碼任一符合即接受。共享班號判定：任一段承攬代碼不在該段行銷代碼集合內。兩種模式都以第一段第一個有效行銷條目為主要航空：`airline_code`＝行銷代碼、`airline`＝行銷名稱（不含「（承攬：…）」後綴）、`airline_tag`＝`承攬：共享段承攬名稱`（只列共享段，依航段順序以承攬代碼去重、「、」分隔；名稱缺時取該段→metadata→代碼；無共享段 `""`）。`stops`＝實際去程轉機次數（只解析去程 segments，回程依賴 provider 對兩腿遵守同一 `max_stops`）。
5. **compose（`bot/line.py`／`bot/telegram.py`／`web_api.py`）**：LINE 每則 Flex carousel 最多 5 筆、Telegram 每則訊息最多 5 筆，超過拆多則，全域最多 5 則共 25 筆。每位使用者依個人「回傳筆數」設定（5／10／15／20／25，預設 5）在所有個人查詢（每日推播、`/result`、設定頁「立即查詢」）取最便宜前 N 筆（`/explore-flights-price` 無個人設定維持 25 筆）。來源有回傳回程起降時間／時長時（Skyscanner），LINE／Telegram／設定頁三管道一致顯示回程行 `回程 {日期}｜{HH:MM}–{HH:MM}（時長）`，回程任一欄位缺漏（含 Google Flights）時只顯示回程日期。`stops>=1` 顯示「轉機 N 次」標籤（LINE bubble 小標籤、Telegram `<code>` 標籤、設定頁 tag），直飛不顯示；共享班號另顯示「承攬：承攬名稱」tag，空間不足時先降級為精簡 tag「承攬」重組再依既有規則裁切（設定頁窄版 `<=520px` 只顯示精簡 tag）。全部查詢失敗時 `/result` 回錯誤訊息、每日推播不送、API 回 `status=error`。設定頁查詢直接回 JSON，不送聊天訊息。

## 日期語意

- **單一來回日期**：`date_start` 是出發日、`date_end` 是回程日，一次只查這一組日期；沒有旅遊天數與搜尋區間限制。
- 未設定個人日期時預設「明天出發、回程＝出發 +7 天（含頭尾 8 天）」，隨本地當日動態重算。
- 已設定的固定日期跨日後若出發日早於今天，自動順延至明天起並維持相同天數（寫回個人設定）。
- 出發日必須是今天或之後，回程日不得早於出發日（同日允許）；無上限。

## 多使用者模型

- 任何個人 1:1 聊天使用者加入或互動即可使用；無 allowlist。
- LINE 與 Telegram 的個人設定都由共用設定網頁編輯（token 認證見 `web-settings.md`）。個人設定存 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），重啟保留；未設定欄位 fallback 到 config 或當日動態預設。
- 設定網頁的機場清單（142 筆）與航空公司對照表（129 家，僅供勾選與顯示名稱）為 repo 內靜態資料（`travelbot/web_data.py`）；`PUBLIC_BASE_URL` 必填用於組設定頁連結（見 `configuration.md`）。
- 每日推播依每位使用者的完整有效條件（含 `source`）分組；相同條件共用一次 provider 搜尋與當日快取，不同回傳筆數在同組內各自截取組訊息（不重複查價）；不同條件或來源各自搜尋。
- 每日推播的搜尋記為無歸屬事件，不計入任何使用者的視窗、也不被限流阻擋；`/result` 立即查詢不受推播開關影響。

## 快取／限流模型

- **當日快取**：同日同條件（含 `max_stops` 與 `source`）第一次有結果後快取在**單一 process 記憶體**，後續查詢不呼叫 provider、不扣次數；只有成功結果進快取。跨午夜只在呼叫 provider 前重新解析日期；provider 回傳後若已跨日不重查（回原查詢結果，`no_results` 不快取，下一個請求再依新日期查）。
- **短時限流（`rate_limit`）**：**針對單一使用者**的滑動視窗（repo config 為 60 分鐘內 15 次），只計該使用者實際呼叫 provider 的搜尋；快取命中不受影響也不計數；其他使用者的查詢量互不影響。歸屬 key：bot 即時查詢與設定網頁查詢＝`channel:user_id`；`/explore-flights-price` 無使用者身分，整個端點共用固定 pseudo-user key（`http:query-token`）。每日推播為系統觸發，寫入無歸屬事件、不受限流阻擋。被擋回 `rate_limited`（不呼叫 provider、不計數）。設 `TRAVEL_BOT_DISABLE_RATE_LIMIT=1`（或 `true`）可在開發時停用檢查（事件照記），見 `configuration.md`。

## SQLite

個人設定、航空公司 override、每日推播設定與狀態、登記名單、搜尋事件與設定網頁 token 雜湊皆存 SQLite（key 為 `channel:user_id`）；資料表與 schema 遷移策略見 `configuration.md`，運作限制見 `known-limitations.md`。
