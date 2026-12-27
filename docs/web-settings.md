# 設定網頁與 API（LINE＋Telegram 共用）

LINE 與 Telegram 使用者都透過同一個單頁設定網頁 `GET /line/settings` 編輯個人設定。LINE 由每則 bot 訊息 quick reply 的「設定」按鈕（桌面版可輸入 `/help` 取得含「開啟設定」按鈕的 Flex 訊息）開啟；Telegram 由 `/start` 歡迎訊息的 inline URL 按鈕「開啟設定」開啟（見 `telegram.md`）。網頁與 `/api/line-web/*` 同時服務 `line:<userId>` 與 `telegram:<chat id>` 兩種綁定使用者。

## 頁面與靜態資源

| 路徑 | 說明 |
| --- | --- |
| `GET /line/settings` | 單頁 HTML（無設定值、無 token）；CSS／JS 直接內嵌於同一份 HTML（CSP 以 `sha256-...` hash 放行），瀏覽器只需一次文件請求，避免 ngrok 免費方案瀏覽器警告頁攔截子資源；頁面先顯示「正在載入設定，請稍候…」，載入完成或錯誤才切換畫面。回應含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff` 與嚴格 CSP（僅同源 API 連線）。 |
| `GET /line/settings/assets/settings.css` | 樣式表資源（頁面已內嵌；保留路徑供測試／直接檢視）。 |
| `GET /line/settings/assets/logic.js` | 前端純邏輯（日期調整、機場／航空公司搜尋、航空公司代碼正規化、草稿比較、通知時間驗證、金額／時長格式、URL 驗證），可由 Node 測試；已內嵌於頁面。 |
| `GET /line/settings/assets/settings.js` | 頁面控制、token 換發、草稿／套用／還原、toast、API 呼叫與結果列表渲染（動態文字一律 `textContent`，不用 `innerHTML`／`eval`）；已內嵌於頁面。 |

## 認證流程（短效 token → 長效 token）

1. LINE「設定」按鈕／`/help` Flex 按鈕與 Telegram `/start` 的 inline URL 按鈕的 URI 為 `{PUBLIC_BASE_URL}/line/settings#token=<short_token>`。短效 token 為隨機不透明字串，綁定 `line:<userId>` 或 `telegram:<chat id>`，效期 **10 分鐘**、**一次性**；每則訊息物件的按鈕各自簽發新 token。
2. 頁面開啟時由 JS 讀取 URL fragment（`#token=...`）並 `POST /api/line-web/token/exchange`（JSON body `{"token":"<short>"}`），成功取得 **24 小時（1 天）**有效、可重複使用的長效 token（絕對效期、不因使用延長；每次換發新增一顆，不撤銷其他有效長效 token）；頁面立即以 `history.replaceState` 清除 fragment，之後以 `Authorization: Bearer <long_token>` 呼叫設定 API。
3. 長效 token 存於瀏覽器 `localStorage`（不可用時 fallback 記憶體），重新整理頁面時沿用，不需再送已使用的短效 token；若短效 token 已過期／已使用且沒有有效長效 token，頁面顯示頻道中立的錯誤（引導回到聊天室點最新訊息上的「設定」或「開啟設定」按鈕）。
4. 短效／長效 token 只存 SHA-256 雜湊於 SQLite（`line_web_short_tokens`／`line_web_long_tokens`）；長效 token 服務重啟後仍有效。短效 token 重複使用、過期、偽造或跨使用者（owner 只由 token 推導，不接受 client 指定 `userId`）皆被拒絕；使用者 A 的長效 token 只能讀寫 A 自己的設定，LINE 與 Telegram 同 raw id 也不碰撞。
5. 長效 token 有效期為簽發後 **24 小時**：驗證時以 `min(expires_at, created_at + 24 小時)` 為上限，超過即失效；LINE 與 Telegram token 相同規則。
6. 除靜態頁面資源與換發 API 外，所有 `/api/line-web/*` API 都需要有效長效 token；未帶／無效／過期／使用 `HTTP_QUERY_TOKEN` 或 short token 一律 401 `{"error":"unauthorized"}`，不洩漏設定或內部錯誤。`/explore-flights-price` 只接受 `HTTP_QUERY_TOKEN`，不接受網頁長效 token。
7. Token 不放 query string（避免 uvicorn access log 記錄）；換發 API 手動解析 JSON，不以 Pydantic 422 回顯輸入；API 與靜態頁皆回 `Cache-Control: no-store`，log 不輸出 token 明文。

## 網頁設定行為

所有設定欄位（目的地、出發／回程日期、轉機次數上限、 「僅限特定航空」checkbox 與其航空公司清單、每日推播開關與時間）都是**草稿編輯**：改動不送出儲存 API，只有按表單最下方的「**套用**」才一次儲存整份表單。

- **套用（整表原子儲存）**：位於設定表單最下方（每日推播區塊之後、查詢結果之前）的唯一「套用」按鈕；各欄位沒有個別套用按鈕。按下時先驗證整份草稿並送出一次 `PUT /api/line-web/settings`：全部欄位合法才在同一 SQLite transaction 寫入 `user_search_settings`（含 `max_stops`）、`user_airline_settings`（未勾「僅限特定航空」／`airlines:null` 時刪除個人航空公司列，表不限）、`user_notify_settings`；任一欄位非法或 client／server／網路失敗時，server 全部欄位維持目前值（不得部分寫入），顯示失敗 toast，所有草稿保留。成功顯示成功 toast 並以 server 回傳值更新頁面。套用進行中按鈕停用、防止重複送出。套用會把當下所有欄位（即使等於 config 預設）寫成個人 override；日後修改 config 預設不會影響已按過套用的使用者。
- **還原變更**：按「還原變更」時重新 `GET /api/line-web/settings` 取得 server 當下已存值、丟棄所有未套用草稿並更新控制項；不修改 server 資料、不清除個人設定或 token。`GET` 設定與還原為純讀取：跨日後已過期的日期等資料只在記憶體正規化回傳，不寫回 DB。成功顯示 toast；讀取失敗顯示錯誤 toast、server 不受影響且草稿保留。
- **未套用防護與立即查詢**：表單值與最近一次載入／套用／還原的 server 值不同（正規化後比較：目的地以解析後的 3 碼代碼比較、轉機次數上限選取值、「僅限特定航空」勾選狀態、勾選時的航空公司集合（未勾時忽略隱藏清單）、推播開關與時間欄內容）即視為有未儲存改動。此時按「立即查詢」不呼叫查詢 API、不查價、不扣每日額度或限流，只顯示提示先按「套用」的錯誤 toast，草稿保留。沒有未儲存改動時以 server 已存設定呼叫 `POST /api/line-web/query`；結果列表與「查詢中」／筆數／無結果／錯誤狀態維持在查詢結果區顯示（非 toast）；查詢不自動儲存草稿。查詢與 LINE／Telegram `/result`、每日推播、HTTP API 共用同一 provider 管線、依所選 `max_stops` 單次查詢（無直飛→轉機 fallback）、當日快取（key 含 `max_stops`）、每日額度與全域短時限流；快取命中不呼叫 provider、不扣額度；驗證失敗不呼叫 provider、不扣額度；不送任何 LINE／Telegram 訊息。
- **目的地**：可輸入的搜尋下拉（combobox）＋整表「套用」。靜態清單收錄 16 個國家／地區共 142 筆機場（亞洲 49 筆僅收 2026 年 12 月冬季班表有定期客運直飛台灣的機場；歐美澳維持主要國際機場）：日本、韓國、泰國、中國（含香港、澳門）、新加坡、越南、義大利、德國、法國、奧地利、捷克、英國、澳洲、美國（每筆含 IATA 3 碼、中文名、英文名與國家／地區 `country`；台灣機場、其他亞洲國家機場與純國內線／小型機場不收；義大利僅留主要國際門戶）。選單選項、欄位初始／選取後與頁首「目前航線」的目的地均顯示「`country`・中文名（代碼）」（例如「日本・福岡機場（FUK）」，origin 仍顯示代碼）；清單外代碼（含已移除國家或不在清單內的已儲存目的地）顯示代碼本身。欄位右側提供 X 清除按鈕（`aria-label="清除目的地"`），僅在輸入框有內容時顯示；按下後一次清空輸入框、隱藏 X 並展開全部機場選項，不 focus 輸入框／不主動彈出行動裝置鍵盤，只更新草稿不送 API。可依代碼／中文／英文／繁中 `country` 片段不分大小寫過濾並選取（多詞以空白分隔為 AND，例如「日本」列出日本機場、「德國 法蘭克福」符合 FRA；國家搜尋沿用子字串比對，輸入「德國」也會命中機場名含「德國」的拉斯維加斯 LAS）；欄位顯示目前目的地完整名稱時，focus 仍列出全部機場。選取或輸入只更新草稿，實際值／套用 API 仍送出 3 碼代碼（trim 後轉大寫、不得等於 config `origin`）；也可直接輸入清單外合法 3 碼 IATA。非法格式或等於出發地於套用時顯示錯誤 toast、整表不儲存。提示文字引導選取／輸入後按表單最下方「套用」。
- **出發／回程日期**：兩個原生 HTML `<input type="date">`（datepicker，不自行繪製月曆）。出發日可選今天或之後任一日期（`min` 為 server 當日 `today`、無上限），回程日可選出發日或之後任一日期（`min` 為出發日、無上限），同日允許；已儲存的日期依儲存值顯示。變更出發日時若新出發日晚於目前回程日，回程日自動改為新出發日；目前回程日仍不早於新出發日則維持；目前回程日為空白時維持空白（不自動填入）。按套用時驗證兩個日期皆為合法 `YYYY-MM-DD`、出發日不得早於 server 當下今天、回程日不得早於出發日；空白視為必填驗證失敗，顯示錯誤 toast、整表不儲存、草稿保留。
- **轉機次數上限**：查詢條件區的下拉選單，選項與值為空值「不限航班」、`0`「直飛」、`1`「最多轉機 1 次」、`2`「最多轉機 2 次」；未設定（`null`）顯示「不限航班」。`1`／`2` 是「最多」而非「剛好」，可包含直飛與較少轉機，實際顯示依每筆行程的去程轉機次數；`0` 只回直飛行程。改選只更新草稿、不即時送 API，套用時與其他欄位同一 transaction 儲存（空值送 `max_stops:null`）；還原變更回復 server 值；未套用的變更與其他欄位一樣會擋立即查詢。舊版設定頁分頁不送此欄位，按套用時 server 會視為 `null`（不限），升級後請重新整理設定頁。
- **航空公司（「僅限特定航空」checkbox）**：「查詢條件」的航空公司區塊有 checkbox「僅限特定航空」，**預設不勾**；未勾時航空公司選擇區（已選標籤、選擇按鈕／面板／搜尋框／清單、新增 2 碼代碼輸入與提示）整體隱藏，查詢**不限航空公司**（Google Flights 回傳全部結果，不因航空公司不在 129 家對照表或 allowlist 而略過）。勾選才顯示既有航空公司選擇區；勾選／取消只更新草稿與顯示狀態、不即時送 API、不 focus 輸入框。勾選後：由獨立觸發按鈕（「選擇航空公司」）展開／收合下拉面板，開啟時不 focus 搜尋框、不主動彈出行動裝置鍵盤；面板內含搜尋框與多選清單，只有使用者主動點搜尋框時才 focus／開鍵盤；可依代碼／中文名／英文名片段不分大小寫過濾，列出內建航空公司對照表全部選項（亞洲含中東／中亞／高加索／俄羅斯、歐洲、北美主要航空＋知名廉航共 129 家，僅供勾選與名稱顯示）＋目前清單中的自訂代碼；選項顯示名稱與代碼（中文名優先，無中文用英文名，兩者皆無用代碼本身，例如 `U2` → `easyJet（U2）`、`CI` → `中華航空（CI）`、`ZZ` → `ZZ`），可勾選／取消多家，目前已選清單以標籤持續顯示（勾選／取消／新增自訂代碼後面板維持展開）。提供「新增 2 碼代碼」輸入：任意 2 碼英數（trim、轉大寫、去重），非法或重複顯示錯誤 toast 且不加入草稿。勾選時至少需選 1 家：嘗試取消最後一家時不變更草稿並顯示既有錯誤 toast；草稿清單為空時按套用顯示「航空公司清單至少需包含 1 家航空公司。」錯誤 toast、不送 API；server 亦拒絕空清單。限制查詢仍不帶 Google airline filter，抓回全部後在本地以**行銷或承攬任一符合且任一段符合即收**比對：行程任一段的任一行銷或承攬航空在所選清單內即接受（例如 NH 行銷、BR 承攬的共享班號選 NH 或選 BR 都可查到，承攬不需在清單或對照表；多段其他段不要求）；所有段皆無符合或 raw 行銷／承攬無法辨識才略過。限制與不限模式的共享班號結果都以行銷航空為主顯示、代碼為行銷代碼，另以獨立 tag 顯示「承攬：承攬名稱」（只列共享段，依航段順序以承攬代碼去重、以「、」分隔），`airline` 欄位不再含「（承攬：…）」後綴、新增 `airline_tag`；未共享班號 `airline_tag=""`。設定頁結果卡片於航空公司標題旁顯示完整共享 tag，窄版（`max-width: 520px`）只顯示精簡 tag「承攬」（省略實際營運航空名稱）。未勾時按套用送出 `airlines:null`（清除已存的個人限制清單），不驗證隱藏的航空公司清單。點擊面板外或按 Escape／Enter（搜尋框）關閉面板，觸發按鈕與搜尋框 `aria-expanded` 同步更新。所有改動只更新草稿，按套用才儲存。
- **每日推播**：開關＋時間輸入（嚴格兩位數 24 小時制 `HH:MM`，`00:00`～`23:59`）。時間輸入在手機顯示**完整鍵盤**（不使用 `inputmode="numeric"` 等只出數字鍵盤的模式，可輸入冒號）。開啟時 `start_date` 由 `notify_start_date` 決定：設定時間晚於目前本地時間則為今天，否則明天；當日已推由每日 push claim 排除。關閉時清除時間並關閉推播，當日已推狀態保留；停用狀態下不驗證時間欄位內容（即使草稿含非法／非空字串，套用仍成功關閉並清空 server 時間）。開啟時非法時間於套用顯示錯誤 toast、整表不儲存、草稿保留。
- **Toast**：表單操作結果以頁面上的兩個 live region toast 呈現（成功 `role="status"`、失敗 `role="alert"`），自動消失、不阻塞操作、不搶焦點、文字以 `textContent` 設定。範圍包含套用成功、套用失敗（欄位驗證、server、網路）、還原成功／失敗、未套用時查詢提醒、航空公司新增非法／重複、嘗試取消最後一家、勾選「僅限特定航空」但清單為空時按套用。查詢中／筆數／結果／查詢錯誤／無結果維持在查詢結果區，不改用 toast。載入與 token 認證失敗維持整頁提示。
- **查詢結果**：成功以總價升冪顯示最多 20 筆，每筆含航空公司名稱＋代碼、出發地／目的地、出發日／回程日、出發／抵達時間、時長、來回總價（NT$）、來源、查詢時間與安全連結（僅 `http(s)` URL，`target="_blank" rel="noopener noreferrer"`）；`stops>=1` 另顯示「轉機 N 次」小 tag（N 為實際去程轉機次數，例如「轉機 1 次」「轉機 2 次」），`stops=0` 直飛不顯示；共享班號另顯示「承攬：承攬名稱」tag（可與轉機 tag 並列），窄版（`max-width: 520px`）只顯示「承攬」精簡 tag；航空公司名稱只顯示行銷主名稱（不含「（承攬：…）」）。狀態文案：`results` 列結果；`no_results`「查無符合條件的機票。」；`quota_exhausted`「查價額度已用盡，請明天再試。」；`rate_limited`「查詢次數過多，請稍後再試。」；`unconfigured`「目前尚未設定可用查價來源，無法查詢機票」；`error`「查詢暫時無法完成，請稍後再試。」（不回傳 provider 內部 `error_message`）。

## API 契約（`/api/line-web/*`）

所有回應含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`。錯誤格式：驗證 `400 {"error":"invalid_request","field":"<field>","message":"<可讀中文>"}`；認證失敗 `401 {"error":"unauthorized"}`（換發失敗 `{"error":"invalid_token"}`）；未預期錯誤 `500 {"error":"internal_error"}`（不帶內部細節）。Bearer token 可為 LINE 或 Telegram 長效 token，作用對象由 token 綁定的 user_key 推導。

| Method / Path | Auth | Request | 成功回應（200）／備註 |
| --- | --- | --- | --- |
| `POST /api/line-web/token/exchange` | 短效 token（body） | JSON `{"token":"<short>"}` | `{"token":"<long>","expires_at":"<ISO8601 now+1 day>","token_type":"Bearer"}`；malformed body 400；無效／過期／重複使用／偽造 401 `invalid_token`；原子消費短效 token。 |
| `GET /api/line-web/settings` | Bearer long | 無 | `origin`、`destination`、`date_start`、`date_end`、`airlines`（不限航空為 `null`；有限制時為排序後的非空有效清單）、`max_stops`（`null` 不限／`0` 直飛／`1` 最多 1 次／`2` 最多 2 次）、`notify`（`{"enabled":bool,"time":null\|"HH:MM"}`）、`today`、`date_bounds`（含 `start_min` = 今天）、`airports`（16 個國家／地區共 142 筆機場的 `code/zh/en/country` 清單；`country` 為非空繁中國家／地區名）、`airlines_catalog`（`code/zh/en` 全表 129 家，僅供勾選與名稱顯示；亞洲含中東／中亞／高加索／俄羅斯、歐洲、北美主要航空＋知名廉航，無中文者 `zh:null`）。數值為套用個人 override／config／動態預設後的有效值。 |
| `PUT /api/line-web/settings` | Bearer long | 整表 JSON：`{"destination":" kix ","date_start":"YYYY-MM-DD","date_end":"YYYY-MM-DD","airlines":null,"max_stops":null,"notify":{"enabled":true,"time":"HH:MM"}}`；`airlines` 可為 `null`（或省略，表示不限航空公司）或至少 1 家的合法代碼清單（如 `["CI","BR"]`）；`max_stops` 可為 `null`（或省略，表示不限轉機）或非 bool 整數 `0`／`1`／`2`（數字字串、布林、浮點、超範圍皆 400）；`notify.enabled:false` 時 `time` 可省略或不驗證 | 200 最新 settings payload。先驗證全部欄位（目的地正規化／不等於 origin；日期嚴格 `YYYY-MM-DD`、出發日 ≥ 今天、回程 ≥ 出發、同日允許、無上限；`airlines` 為 `null`＝不限，或非空清單 trim／大寫／去重／排序、每碼 2 碼英數，`[]`／空字串／非 list／非法代碼回 400；`max_stops` 僅接受 `null` 或整數 `0`／`1`／`2`，缺 key 視為 `null`（舊版設定頁相容，套用會重置為不限）；notify 關閉不驗時間，開啟需嚴格 `HH:MM`），再由 store 以單一 SQLite transaction 寫 `user_search_settings`（含 `max_stops`）＋`user_airline_settings`（`null` 時刪除該使用者列）＋`user_notify_settings`（關閉時刪 notify 列、保留 `user_daily_push_state`）。任一欄位非法回 400 `field=destination\|date_start\|date_end\|airlines\|max_stops\|notify\|enabled\|time`，全部欄位不儲存；malformed JSON／非物件回 400 `invalid_request`；驗證失敗不查價、不扣額度。 |
| `POST /api/line-web/query` | Bearer long | 無（沿用已儲存有效設定；`airlines:null` 時查詢不限航空公司，`max_stops` 依個人設定／未設定為不限） | 200：`{"status":"results","offers":[...],"failed_dates":[...]}` 或非 results 狀態＋`message`（見上述文案）；`offers` 欄位同 `/explore-flights-price`（含 additive `stops`: 實際去程轉機次數 0 直飛／N≥1 轉機 N 次與 `airline_tag`: 共享班號完整「承攬：…」、非共享 `""`；`airline` 只放行銷名稱），最多 20 筆、依總價升冪；不送 LINE／Telegram 訊息。 |

## 部署與設定

- **必填 `PUBLIC_BASE_URL`**：需為合法 `https://` 根網址（例如 ngrok reserved domain，不可含 path／query／fragment，尾端斜線正規化移除）；缺少或非法時服務啟動失敗並給明確錯誤。LINE 與 Telegram 的設定入口按鈕皆以它組出。修改 `.env` 後重新啟動服務。
- 設定網頁由單一 FastAPI 服務直接提供，經公開 HTTPS 入口（例如 ngrok）在聊天 in-app browser 開啟；不需新增服務或依賴。若公開入口有 ngrok 免費方案 interstitial，請在實際裝置確認導覽可正常開啟。
- 前端所有 `fetch`（GET／POST）皆附 `ngrok-skip-browser-warning: 1` 請求 header，避免 ngrok 免費方案把 API GET 回應換成瀏覽器警告 HTML（進而造成頁面資料解析失敗／空白）。頁面資源已內嵌於 HTML，不會被警告頁攔截。
- 首次以瀏覽器開啟 ngrok 免費網域的文件導覽會看到一次 ngrok 瀏覽器警告頁（`ERR_NGROK_6024`，每個瀏覽器／網域約 7 天一次；付費方案可移除）；按 **Visit Site** 後設定 cookie 並重新載入即可。這是 ngrok 免費方案限制，無法由 repo 設定移除。
- 短效 token 位於聊天訊息按鈕網址 fragment 與聊天記錄中，10 分鐘後失效；請勿轉分享設定連結。長效 token 存於該瀏覽器 `localStorage`，最長至簽發後 24 小時失效；目前沒有登出／遠端撤銷 UI，清除瀏覽器儲存或等過期即可，從聊天室重新開頁會換發新 token。
- 原生 `<input type="date">` 的行動裝置外觀與推播時間完整鍵盤為平台／瀏覽器行為，需在真手機人工確認（見 `known-limitations.md`）。
