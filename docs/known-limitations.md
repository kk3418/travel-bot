# 已知限制

- 當日快取與查詢鎖只在單一 service process 記憶體；重啟後當天可能重新查詢；請維持單一 uvicorn process、不要多 worker。只有成功結果進快取（`error`／`no_results` 不快取）。
- 預設日期為明天出發～+7 天回程（含頭尾 8 天），隨當日變動（跨日重算）；個人設定的固定日期（LINE 由設定網頁、Telegram 由 `/dates`）不每日重算，但跨日後若出發日早於今天會自動順延到明天起並維持原本天數；重設個人設定（LINE 網頁「重設個人設定」、Telegram `/reset`）回動態預設。時區以 config `timezone` 為準。
- Google Flights 可能以驗證頁限流，屬外部風險，jitter 不保證避免。fast-flights parser 以 1 或 2 段（0 或 1 次轉機）行程為支援範圍；超過 2 段、缺時間／時長、負 layover、無法驗證航空公司（含 `MULTI` 多家聯營）一律靜默略過。
- 多使用者每日推播按收件人數消耗 LINE push 額度；不同使用者可在不同時間到點，各自有效條件不同時各自搜尋、各自計入每日共用額度（無 per-group 保留）。每人每日最多一次；服務在到點分鐘未運行或時間已過不補推；LINE 網頁重設或 Telegram `/reset` 會清除當日已推狀態，同日重新開啟未來時間可再推一次。
- 短時限流為全域合計且只存事件時間在 SQLite；無法按使用者區分，超限時所有人都會被暫時擋下至視窗滑出；每日排程推播不受阻擋但仍會消耗視窗額度（可能延長手動查詢被限流的時間）。
- 個人設定（目的地、日期、航空公司 override）、每日推播設定與每人每日推播狀態、登記名單、LINE 設定網頁 token（`line_web_short_tokens`／`line_web_long_tokens`）皆存 SQLite 並採 additive tables；新增 tables 不 bump schema version（維持 v3，保留既有資料與設定），未來若版本提升會 drop 可重建資料（不寫 migration）。
- 舊 HTTP `GET /query`、舊中文文字指令、舊中文 slash 與 `/days` 已移除；LINE 設定類指令（`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`）、舊待填流程與 LINE 日期選擇器也已由設定網頁取代。iPhone 捷徑／client 需改用 `/explore-flights-price` 與新日期欄位語意（`trip_days` 會被忽略）。
- 中斷後的 reply／push fallback（例如 `/query` ACK 後結果配送）為 at-least-once，可能重複一次；每日排程推播不補送、不重送，跨午夜完成的推播會以實際送達的本地日期計入當日一次上限，排程 task 在送出前被取消時會清除該筆 claim、之後同日重新開啟未來時間仍可推播。
- LINE quick reply 主要支援 iOS／Android；桌面版不顯示整組 quick reply（兩顆「立即查詢」／「設定」按鈕）。桌面版輸入 `/help` 會收到含「開啟設定」URI 按鈕的 Flex 訊息（桌機可按）作為設定入口；`/help` 回覆本身在行動版仍附兩顆 quick reply。LINE in-app browser 的實際開啟／重新整理／token fragment 行為需在真裝置驗證。
- LINE 設定網頁的短效 token 放在訊息連結的 URL fragment，效期 10 分鐘且一次性（每則訊息 token 不同）；舊訊息／分享出去的連結過期後需從最新 LINE 訊息重新點「設定」或桌面輸入 `/help`。長效 token 效期 7 天、存於該瀏覽器 `localStorage`（不可用時 fallback 記憶體），7 天內同一瀏覽器重新整理不需再換發；目前沒有登出／遠端撤銷 UI，清除瀏覽器網站資料或等過期即可。長效 token 以 Bearer header 傳送，不可放查詢參數；短效 token 一律經 fragment 讀取後以 POST body 換發。
- 設定網頁的日期下拉範圍 180／30 天只約束前端選項；日期更新 API 沿用 criteria 驗證（格式、出發日不得早於今天、回程不得早於出發日），不設伺服器上限。既有超範圍日期仍會顯示與查詢，直到使用者重新從下拉選擇。
- 目的地機場清單（東亞、東南亞熱門旅遊國際機場＋義大利）與航空公司名稱對照表為 repo 內靜態資料，非即時外部清單；fast-flights 沒有機場／航空公司查詢 API，因此不提供外部即時搜尋。清單外仍可直接輸入合法 3 碼 IATA；航空公司查無名稱時顯示代碼。
- `PUBLIC_BASE_URL` 為必填的新環境變數（合法 `https://` 根網址）；缺少或非法會使新版服務啟動失敗，既有 `.env` 需先更新再重啟。經既有 ngrok 免費方案對外時，首次瀏覽器導覽 HTML 仍會遇到每次瀏覽器約 7 天一輪的 `ERR_NGROK_6024` 警告頁，按 **Visit Site** 後即可；頁面 CSS／JS 已內嵌於 HTML，且所有網頁 API `fetch` 皆附 `ngrok-skip-browser-warning: 1` header，不會再被 ngrok 警告頁替換成 HTML 而造成空白；頁面在 token 換發與設定載入期間顯示載入提示。`/explore-flights-price` 與設定網頁 API 的認證完全分離。
- `GET /explore-flights-price` 經 ngrok 對外公開，僅單一靜態 token 保護（無 per-client 金鑰或嘗試次數鎖定）；token 外洩時更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟。
- Telegram 出發日 inline 月曆在點選日期時以 `editMessageReplyMarkup` 清除、slash／手動輸入出發日後舊訊息上的月曆按鈕可能殘留，過期或範圍外 callback 只回答並忽略、不改 pending／設定；`/notify` 無待填、無時間範圍外選項；時間一律以 config `timezone` 計算本地時間，無個人時區。
- 前端 JS 測試（`tests/test_web_logic.py`、`tests/test_web_settings_js.py`）需要本機 `node`；未安裝時該些測試會 skip，其餘 Python 測試不受影響。網頁與 `settings.js` 的瀏覽器端互動行為在後續行為測試以真服務＋HTTP／人工目視補強。
