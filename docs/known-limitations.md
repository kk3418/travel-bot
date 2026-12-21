# 已知限制

- 當日快取與查詢鎖只在單一 service process 記憶體；重啟後當天可能重新查詢；請維持單一 uvicorn process、不要多 worker。只有成功結果進快取（`error`／`no_results` 不快取）。
- 預設日期為明天出發～+7 天回程（含頭尾 8 天），隨當日變動（跨日重算）；個人 `/dates` 設定的固定日期不每日重算，但跨日後若出發日早於今天會自動順延到明天起並維持原本天數；`/reset` 回動態預設。時區以 config `timezone` 為準。
- Google Flights 可能以驗證頁限流，屬外部風險，jitter 不保證避免。fast-flights parser 以 1 或 2 段（0 或 1 次轉機）行程為支援範圍；超過 2 段、缺時間／時長、負 layover、無法驗證航空公司（含 `MULTI` 多家聯營）一律靜默略過。
- 多使用者每日推播按收件人數消耗 LINE push 額度；不同使用者可在不同時間到點，各自有效條件不同時各自搜尋、各自計入每日共用額度（無 per-group 保留）。每人每日最多一次；服務在到點分鐘未運行或時間已過不補推；`/reset` 會清除當日已推狀態，同日重新 `/notify` 未來時間可再推一次。
- 短時限流為全域合計且只存事件時間在 SQLite；無法按使用者區分，超限時所有人都會被暫時擋下至視窗滑出；每日排程推播不受阻擋但仍會消耗視窗額度（可能延長手動查詢被限流的時間）。
- 個人設定（目的地、日期、航空公司 override）、每日推播設定與每人每日推播狀態、登記名單存 SQLite（`user_airline_settings`、`user_notify_settings`、`user_daily_push_state` 為 additive tables）；新增 tables 不 bump schema version（保留既有 v3 資料與設定），未來若版本提升會 drop 可重建資料（不寫 migration）。
- 舊 HTTP `GET /query`、舊中文文字指令、舊中文 slash 與 `/days` 已移除；iPhone 捷徑／client 需改用 `/explore-flights-price` 與新日期欄位語意（`trip_days` 會被忽略）。
- 中斷後的 reply／push fallback（例如 `/query` ACK 後結果配送）為 at-least-once，可能重複一次；每日排程推播不補送、不重送，跨午夜完成的推播會以實際送達的本地日期計入當日一次上限，排程 task 在送出前被取消時會清除該筆 claim、之後同日重新 `/notify` 未來時間仍可推播。
- LINE quick reply 主要支援 iOS／Android；桌面版可能不顯示整組 quick reply（含七顆指令按鈕與 `/dates` 的日期選擇器按鈕），仍可手動輸入英文指令與 `YYYY-MM-DD`；`/airlines` 的 Flex 選單按鈕與日期選擇器以外的 Flex 內容仍可顯示。
- 互動設定待填狀態只存記憶體、重啟清空；slash 取消 `/dates` 或 `/airlines add` 待填時不額外移除舊鍵盤（完成／驗證失敗會移除；LINE 日期快選為 quick reply，平台隨新訊息收起）。Telegram 出發日 inline 月曆在點選日期時以 `editMessageReplyMarkup` 清除、slash／手動輸入出發日後舊訊息上的月曆按鈕可能殘留，過期或範圍外 callback 只回答並忽略、不改 pending／設定；`/notify` 無待填、無時間範圍外選項；時間一律以 config `timezone` 計算本地時間，無個人時區。
- `GET /explore-flights-price` 經 ngrok 對外公開，僅單一靜態 token 保護（無 per-client 金鑰或嘗試次數鎖定）；token 外洩時更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟。
