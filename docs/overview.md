# 架構總覽

## 服務組成

- **FastAPI（`travelbot/api.py`）**：單一 process 監聽 `127.0.0.1:8080`（可用 `HOST`／`PORT` 覆寫），提供：
  - `GET /health` 健康檢查；
  - LINE webhook（簽名驗證）；
  - LINE／Telegram 共用設定單頁 `GET /line/settings` 與 `/api/line-web/*` JSON API（短效換 7 天長效 token、整表原子儲存、讀取設定、查詢，見 `web-settings.md`）；
  - 以 `HTTP_QUERY_TOKEN` 保護的 `GET /explore-flights-price` JSON 查詢（見 `http-api.md`）。
- **APScheduler（`travelbot/scheduler.py`）**：每分鐘 tick，把「每日推播已開啟（每位使用者在共用設定網頁開啟）、到點（config `timezone` 的本地 HH:MM）且仍在登記名單」的使用者分組推播；服務在該分鐘未運行或時間已過**不補推**，每人每日最多一次。
- **Telegram long poller（`travelbot/bot/telegram.py`）**：`TELEGRAM_BOT_TOKEN` 空白＝停用；HTTP read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）。
- **SQLite（`travelbot/store.py`）**：所有持久狀態存單一檔案（config `state_file`）。

## 查詢管線

`criteria → plan → provider → outcome → compose`

1. **criteria（`criteria.py`）**：合併個人設定與 config／當日動態預設，產生有效條件（目的地、出發日、回程日、航空公司限制清單、轉機次數上限 `max_stops`：`None`＝不限航班、`0`＝直飛、`1`＝最多轉機 1 次、`2`＝最多轉機 2 次、來源 `source`：`"skyscanner"`（預設）或 `"google"`；預設不限航空、不限轉機與 Skyscanner）。`source` 是個人設定（`user_search_settings.source` additive nullable 欄位，NULL＝預設 Skyscanner）；`/explore-flights-price` 無個人設定，使用系統預設來源 Skyscanner（與未設定個人來源者相同）。cache key 與每日推播分組都含 `source`。
2. **plan（`pricing.py`）**：驗證後交給 provider router。
3. **provider（`provider.py` `RoutingFlightProvider`）**：依 `criteria.source` 路由到 Google Flights 或 Skyscanner provider；兩者皆以「純 HTTP 為主＋最多一次 raw headless Chromium（Playwright `connect_over_cdp`）全頁 fallback」取得完整結果，parser／過濾／去重／排序後輸出同一 `FlightOffer` 契約（`source` 分別為 `Google Flights`／`Skyscanner`）。
   - **Google Flights（`google_flights_provider.py`／`google_flights_signing.py`／`google_flights_browser.py`）**：自建 Google Flights 爬蟲查來回票價：`google_flights_query.py` 自行編碼 `tfs`（與既有查詢位元組相同，不依賴 third-party scraper）。**預設傳輸**以純 HTTP 為主：`httpx` GET `query.url()` 搜尋頁（桌面 Chrome UA、zh-TW／TWD）→ 解析 `window.WIZ_global_data`（`FdrFJe`＝f.sid、`cfb2h`＝bl、`mnsUbf`＝ridgeslice challenge/VM）與 `ds:1` token；頁面 session 快取 10 分鐘（thread lock，可跨查詢重用並重新簽章）。`x-goog-batchexecute-bgr` 簽章由 `google_flights_browser.py` 以 raw CLI 啟動瀏覽器（預設 Playwright 管理的 full Chromium，可選 `TRAVEL_BOT_CHROME_PATH`／系統 Chrome）→ Playwright `connect_over_cdp`＋`new_context()` 載入 route 攔截的離線頁面，在瀏覽器內跑 `ridgeslice` VM 對每個 `f.req` 簽章（一次短命 subprocess 可簽 initial＋loadmore，約 1.1 秒、不載入 Google 完整頁面）；簽章綁定 `f.req`，不同查詢須重新簽章，相同 `(f.sid, sha256(f.req))` 簽章快取 10 分鐘。純 HTTP POST `GetShoppingResults` 取 initial 與 load-more 批次：初始無結果或以 `ds:1` 結構化資料（`data:null`／`errorHasStatus`／payload 空）判 `no_results`（不以 HTML 全文關鍵字誤判）；load-more 在已取得有效批次後收到 `wrb.fr null [9]` 或新批次與已取得批次去重後無新行程即正常終止；最多 6 個新增批次，任何批次失敗／逾時／malformed 整次 error（不輸出部分結果）。**簽章刷新與 fallback**：簽章被拒（HTTP 200 `ErrorResponse` code 13）或簽章產生失敗時，重取頁面／刷新簽章並重試純 HTTP 一次；仍失敗才以 Playwright 全頁 fallback 一次（同樣以 raw CLI 啟動＋`connect_over_cdp`＋桌面 UA CDP override、載入 `query.url()`、按「查看更多航班」直到按鈕消失、擷取初始與 load-more 的 `GetShoppingResults` 回應）。驗證頁／`sgsync`／`/sorry/index`／登入或降級頁／HTTP 非 200／malformed／批次失敗為可重試 `error`、不 fallback、不誤判 `no_results`；純 HTTP 首次 load-more 即 `[9]` 保守視為 error／fallback。parser 對每個 RPC response 只取最後一個含 items 的 streaming payload（舊價／更新價 frame 以最新為準，metadata 跨 frame 合併），跨 response（初始＋load-more）合併後去重；空結果／errorHasStatus／RPC 空 payload 為 `no_results`，解析錯誤、RPC `ErrorResponse`（非 code 13）、缺有效 `wrb.fr` frame、瀏覽器／頁面驗證或逾時為可重試 `error`（多批次中任一失敗即整次失敗，不輸出部分結果）。查詢以所選 `max_stops` 編碼去回程兩腿的 `tfs`（`None` 不帶欄位＝不限；`0/1/2` 帶上限），parser 以實際去程 segments 數計算 `stops = len(segments) - 1`，`max_stops` 非 None 時本地過濾 `stops <= max_stops`，不限時接受任意非空段數，去重鍵包含實際 `stops`；重試延遲加入隨機 jitter（基準 × U(2/3, 4/3)），`_search_date` 以 `per_request_timeout_seconds` 做跨 attempt 整體 deadline（含可讀逾時 error_message）。每次 provider 搜尋外部仍只計 1 次每日額度與 1 次限流事件；`Playwright` import 為 lazy（缺套件／browser 時只影響需要瀏覽器的簽章或 fallback，轉可讀可重試 error）。Google 簽章機制、RPC 格式、streaming frame 與頁面 DOM 皆非官方契約，可能改版失效；Playwright 套件與 Chromium 安裝見 `development.md`。
   - **Skyscanner（`skyscanner_provider.py`／`skyscanner_transport.py`／`skyscanner_browser.py`）**：查詢固定 1 成人、經濟艙、zh-TW／TWD／TW 來回，booking URL 為 `https://www.skyscanner.com.tw/transport/flights/{origin}/{destination}/{YYMMDD}/{YYMMDD}/?adults=1&currency=TWD&locale=zh-TW`。**預設純 HTTP**：`httpx` GET 搜尋頁（桌面 Chrome UA）取得 session cookies、airport `entityId` 與 `viewId`；cookies／entityId 快取 10 分鐘（600 秒，thread lock；到期或不同航線缺 entityId 時補抓搜尋頁、merge entities）→ POST `/g/radar/api/v2/web-unified-search/` → 需要時每 1 秒 GET `/{sessionId}` poll 至 `context.status=="complete"`（response 完整取代前一版，不合併；`complete` 且 `itineraries.results=[]` 才是 `no_results`，絕不回 partial；缺 results 或 poll 到 deadline 為 error）。**反爬／fallback**：HUMAN Security/PerimeterX 可能回 HTTP 403 `reason=blocked`／captcha challenge；遇 blocked 立即清 session 與 cookies、在同一 fetch 內重新 GET＋純 HTTP 重試一次，仍 blocked 才用剩餘 deadline 執行一次 raw headless Chromium 全頁 fallback（`--use-mock-keychain`、CDP 桌面 UA override、攔截 `web-unified-search` POST／poll response 至 complete；captcha 頁或逾時回可讀 error；fallback 失敗即停止、不再回 HTTP／不再重試外層）；非 blocked 的 HTTP 非 200／malformed／缺 context 等由外層 `max_attempts=2`＋jitter 重試（Skyscanner 預設整體 deadline 45 秒）。**解析**：只讀 `itineraries.results[]`，價格取 `price.raw` 以 `Decimal` `ROUND_CEILING` 轉整數 TWD（顯式 currency 非 TWD 略過）、恰 2 legs（去程 origin→dest `date_start`、回程 dest→origin `date_end`，機場以 `displayCode` 比對）、略過 `isSelfTransfer=true`、驗證 segments 串接／時間／stopCount／duration；保留去程與回程起降時間／時長（供 LINE／Telegram／設定頁顯示回程時間）及去程 stops；主要航空為去程第一段 `marketingCarrier`（名稱缺用代碼）、共享 tag 只列去程 operating code ≠ marketing code 者（「承攬：名稱、名稱」）；航空公司限制與 Google 一致只看去程行銷或承攬 code，`max_stops` 去回程都套用；去重鍵與排序同 Google。radar API／headers／entityId／HUMAN Security 皆非官方契約，可能改版或限流；log 不記 cookies／sessionId／body。
4. **outcome（`service.py`）**：依總價排序取最便宜前 25 筆；查價異常或無法解析的航班／日期靜默不顯示。每次 cache miss 只以有效 `max_stops` 呼叫 provider 一次，不再有「直飛 no_results 再查轉機」的第二次呼叫；`no_results`／`error` 不快取。`stops` 為實際去程轉機次數（Parser 只解析去程 segments，回程轉機依賴 Google 對兩腿遵守同一 `max_stops`）。**不限與限制模式都不帶 Google airline filter**（抓回 Google 搜尋頁與 RPC 的完整結果清單，再由本地篩選）；parser 從原始 Google 回應解析每段行銷班號（segment `[15]`；無 `[15]` 時行銷＝承攬）與承攬班號（segment `[22]`）。不限模式接受所有結構合法行程（含 129 家對照表外航空公司、聯營與 raw malformed fallback；raw 完整時顯示行銷主名稱＋共享 tag，raw 不完整／malformed 時沿用最佳可得承攬端名稱、`airline_tag=""`）。限制模式（`airlines` 非空）以**行銷或承攬任一符合**且**任一段符合即收**：行程任一段的任一行銷或承攬航空代碼在所選清單內即接受，所有段皆無符合才拒絕；承攬不需在清單或 metadata、不因缺 metadata 而略過，任一段行銷／承攬 raw malformed 仍 fail-closed 略過；legacy 無 raw 資料時可見航空代碼任一在清單內即接受。共享班號判定：任一段承攬代碼不在該段行銷代碼集合內；限制與不限模式皆以第一段第一個有效行銷條目為主要航空，`airline_code` 為該行銷代碼、`airline` 為行銷名稱（不再含「（承攬：…）」後綴），新增 `airline_tag` 為 `承攬：共享段承攬名稱`（只列共享段，依航段順序以承攬代碼去重、以「、」分隔；名稱缺時取該段→metadata→代碼）；無共享段 `airline_tag=""`。
5. **compose（`bot/line.py`／`bot/telegram.py`／`web_api.py`）**：LINE 每則 Flex carousel 最多 5 筆、Telegram 每則訊息最多 5 筆，超過拆成多則，全域最多 5 則共 25 筆；每位使用者再依個人「回傳筆數」設定（5／10／15／20／25，預設 5）於所有個人查詢（每日推播、LINE／Telegram `/result`、設定頁「立即查詢」）只取最便宜前 N 筆（仍每則最多 5 筆，N=25 最多 5 則；`/explore-flights-price` HTTP API 無個人設定維持最多 25 筆）；`stops>=1` 的 offer 在 LINE Flex bubble 顯示「轉機 N 次」小標籤、Telegram 標題加 `<code>轉機 N 次</code>`、設定頁結果卡片顯示「轉機 N 次」tag（N 為實際去程轉機次數，例如 1／2／3），`stops=0` 直飛不顯示；共享班號在 LINE／Telegram 訊息與設定頁結果卡片另顯示獨立 tag「承攬：承攬名稱」（LINE／Telegram 與既有轉機 tag 並列／堆疊，設定頁窄版 `<=520px` 只顯示精簡 tag「承攬」）；LINE／Telegram 訊息空間不足時先以精簡 tag「承攬」重組再沿用既有裁切／略過，不因完整 tag 較長先丟結果；全部查詢失敗時 `/result` 回錯誤訊息、每日推播不送、API 回 `status=error`。設定網頁查詢直接回結構化 JSON（依個人回傳筆數截取，最多 25 筆），不送聊天訊息。

轉機限制：查詢依有效 `max_stops` 決定 Google 去回程上限（`None` 不限制；`0` 只直飛；`1` 最多 1 次；`2` 最多 2 次），每次查詢只呼叫 provider 一次且不再 fallback；parser 以去程實際 segments 計算 `stops` 並在 `max_stops` 非 None 時本地過濾不超過上限，不限時支援任意段數；只驗證去程 segments，回程依賴 Google 遵守同一 `max_stops`。

## 日期語意

- **單一來回日期**：`date_start` 是出發日、`date_end` 是回程日，一次只查這一組日期；沒有旅遊天數與搜尋區間限制。
- 未設定個人日期時預設「明天出發、回程＝出發 +7 天（含頭尾 8 天）」，隨本地當日動態重算。
- 已設定的固定日期跨日後若出發日早於今天，自動順延至明天起並維持相同天數（寫回個人設定）。
- 出發日必須是今天或之後，回程日不得早於出發日（同日允許）；API 與 criteria 均無上限，網頁 datepicker 只以今天／出發日為 `min`，不設上限。

## 多使用者模型

- 任何個人 1:1 聊天使用者加入或互動即可使用；無 allowlist。
- LINE 與 Telegram 的個人設定都由共用設定網頁編輯（網頁 API 以換發的 **7 天**長效 token 驗證，短效 token 10 分鐘一次性、存 SHA-256 雜湊；長效 token 有效期為簽發後 7 天）。個人設定（目的地、航空公司限制（可為不限）、出發／回程日期、轉機次數上限、回傳筆數、每日推播開關／時間）存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），重啟後保留；未設定欄位 fallback 到 config 或當日動態預設（航空公司未設定＝不限）。
- 設定網頁的機場清單與航空公司名稱對照表（129 家，僅供勾選與顯示名稱，不限制不限航空模式可搜尋的航空公司）為 repo 內靜態資料（`travelbot/web_data.py`）；`PUBLIC_BASE_URL` 必填用於組 LINE／Telegram 設定頁連結（見 `configuration.md`）。
- 每日推播依每位使用者的完整有效條件（含 `source`）分組；相同條件與相同來源共用一次 provider 搜尋與當日快取，不同回傳筆數設定在同一群組內各自以 `outcome.offers[:N]` 組合自己的推播訊息與個人查詢結果（不重複查價）；不同條件或不同來源各自搜尋、各自計入每日額度。所有人未設定時預設回傳筆數為 5、來源為 Skyscanner。
- 每日推播計入短時限流事件但不會被短時限流阻擋；`/result` 立即查詢不受推播開關影響。

## 快取／額度／限流模型

- **當日快取**：同日同條件（含 `max_stops` 與 `source`；不同上限或來源為不同快取鍵）第一次有結果後快取在**單一 process 記憶體**，後續查詢不呼叫 provider、不扣次數；只有成功結果進快取（`error`／`no_results` 不快取）。跨午夜只在取得查詢鎖前／等鎖後、呼叫 provider 前重新解析日期；provider 回傳後若已跨日不重查（回傳原查詢結果，`no_results` 不快取，下一個請求再依新日期查）。
- **每日額度（`daily_search_limit`）**：每日實際呼叫 provider（Google Flights 或 Skyscanner）上限，全體使用者與所有入口（LINE／Telegram 聊天、共用設定網頁、每日推播、HTTP API）共用；每次 cache miss 只呼叫 provider 一次、claim 1 次（provider 失敗仍計 1 次），不再有直飛→轉機 fallback 的第二次呼叫。額度用盡回 `quota_exhausted`（不呼叫 provider）。每日推播分組含 `source`，同路線日期但不同來源各自成一組、各計 1 次。
- **短時限流（`rate_limit`）**：全域滑動視窗，只計實際呼叫 provider 的搜尋；每次 cache miss 最多 1 次；快取命中不受限流影響；與每日額度同時觸發時，每日額度用盡優先。每日推播沿用 `enforce_rate_limit=False`：仍會寫入 1 次限流事件（計每日額度），但不會因短時限流被擋（只受每日額度限制）；即時查詢／網頁／HTTP API 被短時限流擋下回 `rate_limited`。

## SQLite tables 職責

個人設定（含 `user_search_settings.max_stops` 與 `user_search_settings.source`，舊 v3 DB 以 additive columns 遷移、既有列預設 NULL＝不限轉機／預設 Skyscanner；個人回傳筆數存 additive 表 `user_push_settings.result_limit`，未設定預設 5，套用每日推播與所有個人查詢）、航空公司限制 override（舊資料列的個人清單於新版首次啟動一次性清除，改為預設不限）、每日推播設定、每人每日已推播狀態、登記名單、短時搜尋事件與 LINE／Telegram 共用設定網頁短效／長效 token 雜湊存在 SQLite（key 為 `channel:user_id`）；schema 策略與資料表細節見 `configuration.md`，運作限制見 `known-limitations.md`。
