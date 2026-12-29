# 設定網頁與 API（LINE＋Telegram 共用）

LINE 與 Telegram 使用者都透過同一個單頁設定網頁 `GET /line/settings` 編輯個人設定。LINE 由每則 bot 訊息 quick reply 的「設定」按鈕、常駐底部 rich menu 的「設定」（送 `/help` 後由 bot 回覆「開啟設定」按鈕；桌面版直接輸入 `/help` 取得 Flex 按鈕）開啟；Telegram 由每則 bot 訊息（含 welcome、`/result` ACK／結果／狀態、每日推播）的 inline URL 按鈕「開啟設定」開啟（見 `telegram.md`）。網頁與 `/api/line-web/*` 同時服務 `line:<userId>` 與 `telegram:<chat id>`。

## 頁面與靜態資源

| 路徑 | 說明 |
| --- | --- |
| `GET /line/settings` | 單頁 HTML（無設定值、無 token）；CSS／JS 內嵌於同一份 HTML（CSP 以 `sha256-...` hash 放行），避免 ngrok 警告頁攔截子資源；載入期間顯示「正在載入設定，請稍候…」。回應含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff` 與嚴格 CSP（僅同源 API 連線）。 |
| `GET /line/settings/assets/settings.css` | 樣式表（頁面已內嵌；保留路徑供測試／直接檢視）。 |
| `GET /line/settings/assets/logic.js` | 前端純邏輯（日期調整、機場／航空公司搜尋、代碼正規化、草稿比較、時間驗證、金額／時長／班機時間／回程行格式化），可由 Node 測試；已內嵌於頁面。 |
| `GET /line/settings/assets/settings.js` | 頁面控制、token 換發、草稿／套用／還原、toast、API 呼叫與結果渲染（動態文字一律 `textContent`）；已內嵌於頁面。 |

## 認證流程（短效 token → 長效 token）

1. LINE quick reply「設定」、`/help` Flex「開啟設定」按鈕、常駐 rich menu「設定」→ `/help` 後的 Flex「開啟設定」按鈕，與 Telegram 每則 bot 訊息的 inline「開啟設定」按鈕，其 URI 皆為 `{PUBLIC_BASE_URL}/line/settings#token=<short_token>`。短效 token 為隨機不透明字串，綁定 `line:<userId>` 或 `telegram:<chat id>`，效期 **10 分鐘**、**一次性**；token 是在**訊息送出／回覆產生當下**簽發（不是使用者按下按鈕時），每則訊息／每次 `/help` 回覆各自簽發新 token；之後按下按鈕只會開啟已存在的 token URL 並換發長效 token。
2. 頁面開啟時由 JS 讀取 URL fragment 並 `POST /api/line-web/token/exchange`（JSON body `{"token":"<short>"}`），成功取得 **7 天（168 小時）**有效、可重複使用的長效 token（絕對效期、不因使用延長；每次換發新增一顆，不撤銷其他有效長效 token）；頁面立即以 `history.replaceState` 清除 fragment，之後以 `Authorization: Bearer <long_token>` 呼叫設定 API。
3. 長效 token 存於瀏覽器 `localStorage`（不可用時 fallback 記憶體），重新整理沿用；若短效 token 已過期／已使用且沒有有效長效 token，頁面顯示頻道中立錯誤（引導回聊天室點任一近期 bot 訊息的「設定」／「開啟設定」按鈕，或 LINE 底部 rich menu「設定」→「開啟設定」重新取得連結）。
4. 短效／長效 token 只存 SHA-256 雜湊於 SQLite（`line_web_short_tokens`／`line_web_long_tokens`，欄位見 `configuration.md`）；長效 token 服務重啟後仍有效。短效 token 重複使用、過期、偽造或跨使用者（owner 只由 token 推導，不接受 client 指定 `userId`）皆拒絕；使用者 A 的長效 token 只能讀寫 A 自己的設定，LINE 與 Telegram 同 raw id 也不碰撞。
5. 長效 token 驗證以 `min(expires_at, created_at + 7 天)` 為上限；LINE 與 Telegram 相同規則。
6. 除靜態頁面資源與換發 API 外，所有 `/api/line-web/*` API 都需要有效長效 token；未帶／無效／過期／使用 `HTTP_QUERY_TOKEN` 或 short token 一律 401 `{"error":"unauthorized"}`。`/explore-flights-price` 只接受 `HTTP_QUERY_TOKEN`，與本體系完全分離。
7. Token 不放 query string（避免 access log 記錄）；換發 API 手動解析 JSON、不以 Pydantic 422 回顯輸入；API 與靜態頁皆回 `Cache-Control: no-store`，log 不輸出 token 明文。

## 網頁設定行為

所有設定欄位都是**草稿編輯**：改動不送出，只有按表單最下方的「**套用**」才一次儲存整份表單。

- **機票來源**：「查詢條件」區塊的下拉選單 `source`，選項順序 `skyscanner`「Skyscanner」（第一項、預設）、`google`「Google Flights」。每位使用者各自保存，用於設定頁立即查詢、LINE／Telegram `/result` 與每日推播。canonical 值為小寫 `google`／`skyscanner`。結果列表連結與來源欄位依實際 offer 顯示。
- **回傳筆數**：「機票來源」正下方的下拉選單 `resultLimit`（5／10／15／20／25，預設 5）；提示「適用每日推播、LINE／Telegram 立即查詢與設定頁查詢；每則訊息最多 5 筆。」。截取規則見 `overview.md` compose 段；關閉每日推播仍可選取並保存。
- **套用（整表原子儲存）**：表單最下方唯一的「套用」按鈕，各欄位無個別套用。按下先驗證整份草稿再送一次 `PUT /api/line-web/settings`：全部合法才在同一 SQLite transaction 寫入（表細節見 API 表）；任一欄位非法或失敗時 server 全部維持原值（不得部分寫入）、顯示失敗 toast、草稿保留。成功顯示 toast 並以 server 回傳值更新頁面。套用進行中按鈕停用。套用會把當下所有欄位寫成個人 override（即使等於 config 預設）。
- **還原變更**：重新 `GET /api/line-web/settings` 取得 server 已存值、丟棄草稿並更新控制項；不修改 server 資料。`GET` 為純讀取：跨日後已過期的日期只在記憶體正規化回傳，不寫回 DB。
- **未套用防護與立即查詢**：表單值與最近一次載入／套用／還原的 server 值不同（正規化後比較：來源、回傳筆數、目的地解析後代碼、轉機上限、「僅限特定航空」勾選與勾選時的清單集合、推播開關與時間）即視為有未儲存改動；此時按「立即查詢」不呼叫 API、不查價、不計限流，只顯示提示先按「套用」的 toast。沒有未儲存改動時以 server 已存設定呼叫 `POST /api/line-web/query`；結果與狀態顯示在查詢結果區（非 toast）。查詢與其他入口共用 provider 管線與當日快取，限流計入該使用者自己的視窗（見 `overview.md`）；不送任何聊天訊息。
- **目的地**：可輸入的搜尋下拉（combobox）。靜態清單為 16 個國家／地區共 142 筆機場（日本、韓國、泰國、中國含港澳、新加坡、越南、義大利、德國、法國、奧地利、捷克、英國、澳洲、美國；每筆含 IATA 3 碼、中文名、英文名與繁中 `country`）。選項、欄位與頁首「目前航線」顯示「`country`・中文名（代碼）」（例如「日本・福岡機場（FUK）」）；清單外代碼顯示代碼本身。欄位右側 X 清除按鈕（`aria-label="清除目的地"`）僅在輸入框非空時顯示，按下清空並展開全部選項、不 focus 輸入框／不彈鍵盤、只更新草稿。搜尋依代碼／中文／英文／`country` 片段不分大小寫過濾（多詞空白分隔為 AND）。實際值送 3 碼代碼（trim 轉大寫、不得等於 config `origin`）；可直接輸入清單外合法 3 碼 IATA。非法格式或等於出發地於套用時顯示錯誤 toast、整表不儲存。
- **出發／回程日期**：兩個原生 `<input type="date">`。出發日 `min` 為 server 當日、回程日 `min` 為出發日，皆無上限、同日允許。變更出發日時若新出發日晚於目前回程日，回程日自動改為新出發日；回程日空白時維持空白。套用時驗證合法 `YYYY-MM-DD`、出發日不早於今天、回程不早於出發；空白視為必填驗證失敗。
- **轉機次數上限**：下拉選單，空值「不限航班」、`0`「直飛」、`1`「最多轉機 1 次」、`2`「最多轉機 2 次」。`1`／`2` 是「最多」而非「剛好」。空值套用時送 `max_stops:null`。
- **航空公司（「僅限特定航空」checkbox）**：**預設不勾**；未勾時航空公司選擇區整體隱藏，查詢不限航空公司。勾選才顯示選擇區：由獨立按鈕（「選擇航空公司」）展開面板，開啟時不 focus 搜尋框、不彈鍵盤；面板含搜尋框與多選清單（內建 129 家對照表＋目前清單中的自訂代碼；選項顯示名稱與代碼，中文名優先，例如 `CI` → `中華航空（CI）`），已選清單以標籤持續顯示。提供「新增 2 碼代碼」輸入（任意 2 碼英數，trim／轉大寫／去重；非法或重複顯示錯誤 toast）。勾選時至少需選 1 家：取消最後一家不變更草稿並顯示錯誤 toast；清單為空按套用顯示「航空公司清單至少需包含 1 家航空公司。」且不送 API；server 亦拒絕空清單。比對與共享班號顯示規則見 `overview.md` 查詢管線（outcome 段）。未勾時按套用送 `airlines:null`（清除已存清單），不驗證隱藏清單。點面板外或 Escape／Enter 關閉面板，`aria-expanded` 同步更新。
- **每日推播**：開關＋時間輸入（嚴格 `HH:MM`，`00:00`～`23:59`；手機顯示完整鍵盤、可輸入冒號）。開啟時 `start_date` 由 `notify_start_date` 決定：設定時間晚於目前本地時間則今天，否則明天；同一 (日期, 時刻) slot 已推由 push claim 排除，改到今天稍後的時刻會再推。關閉時清除時間、當日已推狀態保留；停用狀態不驗證時間欄位內容。開啟時非法時間於套用顯示錯誤 toast、整表不儲存。
- **Toast**：表單操作結果以兩個 live region toast 呈現（成功 `role="status"`、失敗 `role="alert"`），自動消失、不搶焦點、`textContent` 設定。查詢中／筆數／結果／錯誤維持在查詢結果區；載入與 token 認證失敗維持整頁提示。
- **查詢結果**：成功以總價升冪顯示截取後最多 N 筆，每筆含航空公司名稱＋代碼、航線、日期、出發／抵達時間（顯示為 24 小時制 `HH:MM`，與 LINE／Telegram 訊息一致；API `departure_time`／`arrival_time` 維持 `HH:MM:SS`，由前端格式化）、回程行（來源有回程起降時間／時長時顯示，格式見 `overview.md` compose 段）、時長、來回總價（NT$）、來源、查詢時間與安全連結（僅 `http(s)`，`target="_blank" rel="noopener noreferrer"`，文字依來源顯示「查看 Google Flights」／「查看 Skyscanner」）；轉機與承攬 tag 顯示規則見 `overview.md` compose 段。狀態文案：`no_results`「查無符合條件的機票。」；`rate_limited`「查詢次數過多，請稍後再試。」；`unconfigured`「目前尚未設定可用查價來源，無法查詢機票」；`error`「查詢暫時無法完成，請稍後再試。」（不回傳內部 `error_message`）。

## API 契約（`/api/line-web/*`）

所有回應含 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`。錯誤格式：驗證 `400 {"error":"invalid_request","field":"<field>","message":"<可讀中文>"}`；認證失敗 `401 {"error":"unauthorized"}`（換發失敗 `{"error":"invalid_token"}`）；未預期錯誤 `500 {"error":"internal_error"}`。Bearer token 可為 LINE 或 Telegram 長效 token，作用對象由 token 綁定的 user_key 推導。

| Method / Path | Auth | Request | 成功回應（200）／備註 |
| --- | --- | --- | --- |
| `POST /api/line-web/token/exchange` | 短效 token（body） | JSON `{"token":"<short>"}` | `{"token":"<long>","expires_at":"<ISO8601 now+7 days>","token_type":"Bearer"}`；malformed body 400；無效／過期／重複使用／偽造 401 `invalid_token`；原子消費短效 token。 |
| `GET /api/line-web/settings` | Bearer long | 無 | `origin`、`destination`、`date_start`、`date_end`、`airlines`（不限為 `null`；有限制為排序後非空清單）、`max_stops`（`null`／`0`／`1`／`2`）、`source`（canonical `"skyscanner"`／`"google"`；未設定為 `"skyscanner"`）、`result_limit`（`5`～`25`；未設定預設 5，關閉推播仍回傳）、`notify`（`{"enabled":bool,"time":null\|"HH:MM"}`，不含 `result_limit`）、`today`、`date_bounds`（含 `start_min`＝今天）、`airports`（142 筆 `code/zh/en/country`）、`airlines_catalog`（129 家 `code/zh/en`，無中文 `zh:null`）。數值為套用個人 override／config／動態預設後的有效值。 |
| `PUT /api/line-web/settings` | Bearer long | 整表 JSON：`{"destination":"kix","date_start":"YYYY-MM-DD","date_end":"YYYY-MM-DD","airlines":null,"max_stops":null,"source":"google","result_limit":5,"notify":{"enabled":true,"time":"HH:MM"}}` | 200 最新 settings payload。先驗證全部欄位再以單一 transaction 寫入 `user_search_settings`（含 `max_stops`、`source`）＋`user_airline_settings`（`airlines:null` 時刪除該使用者列＝不限）＋`user_notify_settings`（關閉時刪 notify 列、保留已寫入的推播 slot 狀態）＋`user_push_settings`（回傳筆數，關閉推播仍保留）。驗證：目的地正規化且不等於 origin；日期嚴格 `YYYY-MM-DD`、出發 ≥ 今天、回程 ≥ 出發；`airlines` 為 `null`（或省略＝不限）或非空清單（trim／大寫／去重／排序、每碼 2 碼英數；`[]`／空字串／非法代碼 400）；`max_stops` 僅 `null` 或整數 `0`／`1`／`2`（缺 key 視為 `null`；數字字串、布林、浮點、超範圍 400）；`source` 缺 key 時保留目前 stored 值（無 stored 則預設 skyscanner、不寫入 override），合法字串為 trim＋小寫後的 `google`／`skyscanner`（顯式 `null`／空字串／非字串／其他值 400）；top-level `result_limit` 僅接受整數 `5`／`10`／`15`／`20`／`25`（顯式 `null`／字串／布林／浮點／其他整數 400）、缺 key 時相容讀舊版 `notify.result_limit`（同值域）、兩者皆缺視為預設 5、同時出現以 top-level 為準、關閉推播仍驗證保存；notify 關閉不驗時間、開啟需嚴格 `HH:MM`。任一欄位非法回 400 `field=<名稱>`、全部不儲存；malformed JSON 400 `invalid_request`；驗證失敗不查價、不計限流。 |
| `POST /api/line-web/query` | Bearer long | 無（沿用已儲存有效設定） | 200：`{"status":"results","offers":[...],"failed_dates":[...]}` 或非 results 狀態＋`message`（文案見上）。`offers` 欄位同 `/explore-flights-price`（含 `stops`、`airline_tag`、`return_departure_time`／`return_arrival_time`／`return_duration_minutes`，回程欄位語意見 `http-api.md`），`source`／`booking_url` 依該使用者所選來源；依查詢完成當下的個人 `result_limit` 截取最便宜前 N 筆（同條件快取仍保留完整最多 25 筆供其他使用者／HTTP API 使用）、總價升冪；不送聊天訊息。 |

## 部署與設定

- **必填 `PUBLIC_BASE_URL`**：合法 `https://` 根網址（不可含 path／query／fragment，尾端斜線正規化移除）；缺少或非法時啟動失敗。修改 `.env` 後重啟服務。
- 設定網頁由單一 FastAPI 服務直接提供，經公開 HTTPS 入口（例如 ngrok）在聊天 in-app browser 開啟；不需新增服務或依賴。
- 前端所有 `fetch` 皆附 `ngrok-skip-browser-warning: 1` header，避免 ngrok 免費方案把 API 回應換成警告 HTML；頁面資源已內嵌，不被警告頁攔截。首次以瀏覽器開啟 ngrok 免費網域會看到一次警告頁（`ERR_NGROK_6024`，每瀏覽器／網域約 7 天一次），按 **Visit Site** 即可；此為 ngrok 免費方案限制。
- 短效 token 在聊天訊息按鈕網址 fragment 中，自訊息送出／回覆產生起 10 分鐘後失效；請勿轉分享設定連結。長效 token 存該瀏覽器 `localStorage`，最長至簽發後 7 天；無登出／撤銷 UI，清除瀏覽器儲存或等過期即可。長效 token 過期後，LINE 可由任一則近期訊息的 quick reply「設定」或底部 rich menu「設定」→「開啟設定」、Telegram 可由任一則近期訊息的 inline「開啟設定」按鈕重新換發；常駐按鈕與平台限制見 `line.md`、`telegram.md`、`known-limitations.md`。
- 原生 `<input type="date">` 的行動裝置外觀與推播時間鍵盤為平台行為，需真手機確認（見 `known-limitations.md`）。
