# LINE 設定網頁與 API

LINE 使用者透過每則 bot 訊息 quick reply 的「設定」按鈕（桌面版可輸入 `/help` 取得含「開啟設定」按鈕的 Flex 訊息）開啟單頁設定網頁。此網頁與 API 只服務 LINE 頻道；Telegram 維持原本的聊天室指令與互動設定。

## 頁面與靜態資源

| 路徑 | 說明 |
| --- | --- |
| `GET /line/settings` | 單頁 HTML（無設定值、無 token）；CSS／JS 直接內嵌於同一份 HTML（CSP 以 `sha256-...` hash 放行），瀏覽器只需一次文件請求，避免 ngrok 免費方案瀏覽器警告頁攔截子資源；頁面先顯示「正在載入設定，請稍候…」，載入完成或錯誤才切換畫面。回應含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff` 與嚴格 CSP（僅同源 API 連線）。 |
| `GET /line/settings/assets/settings.css` | 樣式表原始資源（頁面已內嵌；保留路徑供測試／直接檢視）。 |
| `GET /line/settings/assets/logic.js` | 前端純邏輯（日期選項／調整、機場搜尋、航空公司名稱 fallback、通知時間驗證、金額／時長格式、URL 驗證），可由 Node 測試；已內嵌於頁面。 |
| `GET /line/settings/assets/settings.js` | 頁面控制、token 換發、API 呼叫與結果列表渲染（動態文字一律 `textContent`，不用 `innerHTML`／`eval`）；已內嵌於頁面。 |

## 認證流程（短效 token → 長效 token）

1. LINE「設定」按鈕／`/help` Flex 按鈕的 URI 為 `{PUBLIC_BASE_URL}/line/settings#token=<short_token>`。短效 token 為隨機不透明字串，綁定 `line:<userId>`，效期 **10 分鐘**、**一次性**；每則 LINE 訊息物件的按鈕各自簽發新 token。
2. 頁面開啟時由 JS 讀取 URL fragment（`#token=...`）並 `POST /api/line-web/token/exchange`（JSON body `{"token":"<short>"}`），成功取得 **7 天**有效、可重複使用的長效 token（每次換發新增一顆，不撤銷其他未過期長效 token）；頁面立即以 `history.replaceState` 清除 fragment，之後以 `Authorization: Bearer <long_token>` 呼叫設定 API。
3. 長效 token 存於瀏覽器 `localStorage`（不可用時 fallback 記憶體），重新整理頁面時沿用，不需再送已使用的短效 token；若短效 token 已過期／已使用且沒有有效長效 token，頁面顯示錯誤並引導回 LINE 點最新訊息上的「設定」按鈕（桌面版重新輸入 `/help`）。
4. 短效／長效 token 只存 SHA-256 雜湊於 SQLite（`line_web_short_tokens`／`line_web_long_tokens`，additive、不 bump schema version）；長效 token 服務重啟後仍有效。短效 token 重複使用、過期、偽造或跨使用者（owner 只由 token 推導，不接受 client 指定 `userId`）皆被拒絕；使用者 A 的長效 token 只能讀寫 A 自己的設定。
5. 除靜態頁面資源與換發 API 外，所有 `/api/line-web/*` API 都需要有效長效 token；未帶／無效／過期／使用既有 `HTTP_QUERY_TOKEN` 或 short token 一律 401 `{"error":"unauthorized"}`，不洩漏設定或內部錯誤。既有 `/explore-flights-price` 不認識網頁長效 token，維持只接受 `HTTP_QUERY_TOKEN`。
6. Token 不放 query string（避免 uvicorn access log 記錄）；換發 API 手動解析 JSON，不以 Pydantic 422 回顯輸入；API 與靜態頁皆回 `Cache-Control: no-store`，log 不輸出 token 明文。

## 網頁設定行為

- **目的地**：可輸入的搜尋下拉（combobox）＋「套用」。靜態清單收錄東亞、東南亞熱門旅遊地國際機場與義大利機場（每筆含 IATA 3 碼、中文名、英文名），可依代碼／中文／英文片段不分大小寫過濾並選取；仍可直接輸入清單外合法 3 碼 IATA（trim 後轉大寫、不得等於 config `origin`）。非法格式或等於出發地顯示 400 錯誤、不儲存、不查價、不扣額度。
- **出發／回程日期**：兩個下拉選單；出發日選項為 config 時區今天起 180 天（含今天），回程日為所選出發日起 30 天（含出發日）。變更出發日時回程選項重算；原回程若早於新出發日自動改為新出發日，晚於新出發+30 天改為出發+30 天，否則維持原回程。合法變更即時儲存。
  - 180／30 天上限只約束網頁下拉選項；`PUT /api/line-web/settings/dates` API 沿用既有 criteria 驗證（嚴格 `YYYY-MM-DD`、出發日不得早於今天、回程日不得早於出發日、同日允許），**不新增**伺服器端 180／30 天上限。
  - 既有已儲存日期若超出下拉範圍（例如舊 `/dates` 設定的較遠日期），初始仍顯示原有效值且查詢沿用；使用者重新從下拉選擇後才套用新選項範圍。
- **航空公司**：多選清單列出內建航空公司對照表全部選項＋目前清單中的自訂代碼；標籤顯示中文名優先，無中文顯示英文名，兩者皆無顯示代碼（例如 `U2` → `easyJet（U2）`、`FR` → `Ryanair（FR）`、`AZ` → `ITA Airways（AZ）`、自訂未知代碼 `ZZ` → `ZZ`）。至少保留 1 家（嘗試移除最後一家顯示錯誤且不儲存）；可新增任意 2 碼英數代碼（trim、轉大寫、去重；非法代碼顯示錯誤）；「重設航空公司」清除 airlines override、回到 config 預設清單，不動目的地與日期。
- **每日推播**：開關＋時間輸入（嚴格兩位數 24 小時制 `HH:MM`，`00:00`～`23:59`）。開啟時 `start_date` 規則與舊 `/notify HH:MM` 相同：設定時間晚於目前本地時間則為今天，否則明天（不另查當日已推狀態；當日已推由每日推播 claim 排除，不重推）。關閉清除時間並關閉，保留當日已推狀態（沿用舊 `/notify off`）。非法時間顯示 400、不改設定、不查價、不扣額度。
- **重設個人設定**：清除目的地、日期、航空公司 override、每日推播設定（關閉並清時間）與當日已推播狀態，回到 config 預設與當日動態預設（明天出發、+7 天回程）；不清除登記名單與 token。
- **立即查詢**：以目前已儲存的個人有效設定呼叫新的網頁查詢 API，頁面顯示載入狀態；成功以總價升冪顯示最多 20 筆，每筆含航空公司名稱＋代碼、出發地／目的地、出發日／回程日、出發／抵達時間、時長、來回總價（NT$）、來源、查詢時間與安全連結（僅 `http(s)` URL，`target="_blank" rel="noopener noreferrer"`）。狀態文案：`results` 列結果；`no_results`「查無符合條件的機票。」；`quota_exhausted`「查價額度已用盡，請明天再試。」；`rate_limited`「查詢次數過多，請稍後再試。」；`unconfigured`「目前尚未設定可用查價來源，無法查詢機票」；`error`「查詢暫時無法完成，請稍後再試。」（不回傳 provider 內部 `error_message`）。查詢與 LINE／Telegram `/query`、每日推播、既有 HTTP API 共用同一 provider 管線、當日快取、每日額度與全域短時限流；快取命中不呼叫 provider、不扣額度；驗證失敗不呼叫 provider、不扣額度；不送任何 LINE 訊息。

## API 契約（`/api/line-web/*`，與既有路徑分離）

所有回應含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`。錯誤格式：驗證 `400 {"error":"invalid_request","field":"<field>","message":"<可讀中文>"}`；認證失敗 `401 {"error":"unauthorized"}`（換發失敗 `{"error":"invalid_token"}`）；未預期錯誤 `500 {"error":"internal_error"}`（不帶內部細節）。

| Method / Path | Auth | Request | 成功回應（200）／備註 |
| --- | --- | --- | --- |
| `POST /api/line-web/token/exchange` | 短效 token（body） | JSON `{"token":"<short>"}` | `{"token":"<long>","expires_at":"<ISO8601>","token_type":"Bearer"}`；malformed body 400；無效／過期／重複使用／偽造 401 `invalid_token`；原子消費短效 token。 |
| `GET /api/line-web/settings` | Bearer long | 無 | `origin`、`destination`、`date_start`、`date_end`、`airlines`（排序後有效清單）、`notify`（`{"enabled":bool,"time":null\|"HH:MM"}`）、`today`、`date_bounds`（`start_min`、`start_max`、`return_max_offset_days:30`）、`airports`（`code/zh/en` 清單）、`airlines_catalog`（`code/zh/en` 全表，無中文者 `zh:null`）。數值為套用個人 override／config／動態預設後的有效值；既有超範圍日期仍原樣回傳。 |
| `PUT /api/line-web/settings/destination` | Bearer long | `{"destination":" kix "}` | 200 最新 settings payload；400 `field=destination`（格式／等於 origin）。不儲存、不查價。 |
| `PUT /api/line-web/settings/dates` | Bearer long | `{"date_start":"YYYY-MM-DD","date_end":"YYYY-MM-DD"}` | 200 latest settings；400 `field=date_start\|date_end`（格式／出發早於今天／回程早於出發）；無 180／30 天伺服器上限。不儲存。 |
| `PUT /api/line-web/settings/airlines` | Bearer long | `{"airlines":["CI","BR","ZZ"]}` | 200 latest settings；伺服器 trim／轉大寫／去重／至少 1 家、每碼 2 碼英數；非法 400 `field=airlines` 不儲存。 |
| `POST /api/line-web/settings/airlines/reset` | Bearer long | 無／`{}` | 200 latest settings；清除 airlines override（回 config 預設），不動目的地／日期／推播。 |
| `PUT /api/line-web/notify` | Bearer long | `{"enabled":true,"time":"HH:MM"}` 或 `{"enabled":false}` | 200 latest settings；enabled 缺 time／格式非法 400 `field=time`；非 bool enabled 400 `field=enabled`；關閉保留當日已推狀態。 |
| `POST /api/line-web/reset` | Bearer long | 無／`{}` | 200 latest settings（預設目的地／航空公司、明天出發/+7 回程、推播關閉）；清除個人設定、推播設定與當日已推狀態；不清 token／登記名單／他人資料。 |
| `POST /api/line-web/query` | Bearer long | 無（沿用已儲存有效設定） | 200：`{"status":"results","offers":[...],"failed_dates":[...]}` 或非 results 狀態＋`message`（見上述文案）；`offers` 欄位同既有 `/explore-flights-price`（`origin`、`destination`、`departure_date`、`return_date`、`airline`、`airline_code`、`departure_time`、`arrival_time`、`duration_minutes`、`total_price_twd`、`booking_url`、`source`、`queried_at`），最多 20 筆、依總價升冪；不送 LINE 訊息。 |

## 部署與設定

- **必填 `PUBLIC_BASE_URL`**：需為合法 `https://` 根網址（例如既有 ngrok reserved domain `https://<domain>`，不可含 path／query／fragment，尾端斜線正規化移除）；缺少或非法時服務啟動失敗並給明確錯誤。部署新版前先更新 `.env` 的 `PUBLIC_BASE_URL`，再重啟服務；舊版 rollback 會忽略此新變數。
- 新網頁由既有單一 FastAPI 服務直接提供，經既有公開 HTTPS 入口（例如 ngrok）在 LINE in-app browser 開啟；不需新增服務或依賴。若公開入口有 ngrok 免費方案 interstitial，請在實際裝置確認導覽可正常開啟。
- 前端所有 `fetch`（GET／POST）皆附 `ngrok-skip-browser-warning: 1` 請求 header，避免 ngrok 免費方案把 API GET 回應換成瀏覽器警告 HTML（進而造成頁面資料解析失敗／空白）。頁面資源已內嵌於 HTML，不會另外被警告頁攔截。
- 首次以瀏覽器開啟 ngrok 免費網域的文件導覽仍會看到一次 ngrok 瀏覽器警告頁（`ERR_NGROK_6024`，每個瀏覽器／網域約 7 天一次；付費方案可移除）；按 **Visit Site** 後設定 cookie 並重新載入即可。這是 ngrok 免費方案限制，無法由 repo 設定移除。
- 短效 token 位於 LINE 訊息網址 fragment 與聊天記錄中，10 分鐘後失效；請勿轉分享設定連結。長效 token 存於該瀏覽器 `localStorage`，7 天後失效；目前沒有登出／遠端撤銷 UI，清除瀏覽器儲存或等過期即可，從 LINE 重新開頁會換發新 token。
