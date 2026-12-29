# 已知限制

爬蟲機制、比對規則與快取／限流模型見 `overview.md`；此處只列限制本身。

- 當日快取與查詢鎖只在單一 service process 記憶體；重啟後當天可能重新查詢；請維持單一 uvicorn process、不要多 worker。
- 個人設定的固定日期跨日後若出發日早於今天會自動順延到明天起並維持相同天數；時區以 config `timezone` 為準。設定網頁提供「還原變更」，但不提供清除所有設定回預設的 UI（航空公司限制可取消勾選「僅限特定航空」後套用清除回不限）。
- **Google Flights 來源**：簽章 VM（`ridgeslice`）、`GetShoppingResults` RPC、streaming frame、頁面 DOM、欄位 `[15]`／`[22]` 與 `tfs` 皆為非官方契約，Google 改版可能失效。需 Playwright Chromium（安裝見 `development.md`）。簽章綁定 `f.req`：不同查詢各需啟動一次短命簽章 subprocess（約 1.1 秒）。Google 可能以 `sgsync`、`/sorry/index`、驗證／降級頁阻擋，皆為可重試 error；純 HTTP 高頻仍可能被限流；jitter／重試不保證成功。Google payload 沒有回程時間：回程明細與回程轉機次數不在解析範圍，只顯示回程日期，回程轉機只靠 Google 對兩腿遵守同一 `max_stops`。「無法提供價格資訊」的無價行程與「機場異動」（不同機場自我轉乘）由 parser 略過，不在支援範圍。簽章 header／token／cookie 不寫入 log。
- **Skyscanner 來源**：非官方內部 radar API，schema／headers／反爬規則可能改版。HUMAN Security／PerimeterX 可能隨時回 403 `blocked`／captcha（headless／資料中心 IP 更易被擋）；fallback **不繞 captcha**，被擋即回可重試 error。完整結果可能多次 poll（單次 response 可達 6 MB 以上、實際約 9～22 秒）。固定 1 成人、經濟艙、zh-TW／TWD／TW，不支援多乘客／多城市／其他幣別；booking URL 為搜尋頁、非單一行程深連結（airline／max_stops 篩選在本地套用，不編碼於 URL）。同去程同價但回程不同的行程依既有去重規則只留第一筆，顯示的回程時間為第一筆的。cookies／sessionId／body 不寫入 log。
- 多使用者每日推播按收件人數消耗 LINE push 額度；不同條件各自搜尋。同一 `(使用者, 日期, 時刻)` slot 只推一次，但改設定到稍後時刻會再推、當天次數不設上限；服務在到點分鐘未運行或時間已過不補推。
- 已無每日 provider 搜尋總額度：打到外部來源的總量只由 per-user 滑動視窗（15 次／60 分鐘 × 使用者數）與每日推播的分組數決定，無全域上限；高用量下來源封鎖風險由使用者自行承擔。`TRAVEL_BOT_DISABLE_RATE_LIMIT` 停用限流時完全不設限，僅供開發。
- `/explore-flights-price` 以單一靜態 token 授權，所有呼叫方共用同一個限流視窗，無法按實際呼叫方區分。
- 個人設定與 token 皆存 SQLite（資料表與 v3 additive migration 見 `configuration.md`）；schema version 不合時重建資料庫。升級注意：**既有使用者未設定回傳筆數者，個人查詢預設由最多 25 筆變 5 筆**。**舊版設定頁分頁**（未重新整理、載入舊 JS）與新 API 契約不完全相容：不送 top-level `result_limit`（按套用可能把回傳筆數重置為 5）、不送 `max_stops`（視為不限）、不送 `source`（保留既有選擇）、`airlines:null` 契約可能無法套用；**升級部署後請重新整理已開啟的設定頁分頁**。
- 整表「套用」會把當下所有欄位（即使等於 config 預設）寫成個人 override；日後修改 config 預設不影響已按過套用的使用者。
- 中斷後的 reply／push fallback（例如 `/result` ACK 後結果配送）為 at-least-once，可能重複一次；每日排程推播不補送、不重送；跨午夜才送達的推播只記入原本的 (日期, 時刻) slot，不占用新一天（隔天同時刻照常推）；排程 task 在送出前被取消會清除 claim，同日重新開啟未來時間仍可推播。
- LINE 訊息不附 quick reply；常駐底部 rich menu 只在行動版顯示（LINE for PC macOS／Windows 不顯示），桌面版以 `/settings` 的 Flex「開啟設定」按鈕作為設定入口。以 API 設定預設 rich menu（`selected:true` 預設展開、兩格「立即查詢」／「設定」）後，使用者需重新開啟聊天才生效（最長約 1 分鐘）。API 設定的 default 會覆蓋 LINE Official Account Manager 的 default，且 API `GET /v2/bot/richmenu/list` 看不到 OA Manager 建立的 rich menu；啟動 provisioning 只嘗試一次（失敗只 warning、需重啟服務重試）；若曾留下同名但無圖片的孤兒 rich menu（清理 DELETE 失敗），後續啟動只會 warning（set default 400，訊息提示需人工刪除）不自動重建，需人工刪除同名 rich menu。Telegram 只有 `/start` 歡迎訊息附 inline「開啟設定」按鈕；`/result`、每日推播、狀態／錯誤訊息都不附按鈕。Telegram inline 按鈕與 LINE in-app browser 的實際開啟行為需真裝置確認。
- 設定網頁 token：短效 30 分鐘一次性（在聊天按鈕網址 fragment），於入口動作被處理當下簽發（LINE `/settings` 回覆、Telegram `/start`）；舊 URL 過期或已使用即失效、不自動續簽，需重新按 rich menu「設定」或傳 `/start` 取得新連結。長效 7 天存瀏覽器 `localStorage`；無登出／遠端撤銷 UI，清除瀏覽器資料或等過期即可（流程見 `web-settings.md`）。
- 回傳筆數截取以原始最便宜前 N 筆為準：若前 N 筆有 LINE URL 過長或 Telegram 字元超限的 offer，依既有規則略過、不補入第 N 筆之後的行程。設定 25 時 Telegram 逐則送 5 個 `sendMessage`，短 burst 可能偶發 429（官方建議 ≤1 msg/sec），本服務不加額外節流，若遇到再評估。
- 設定網頁日期使用原生 `<input type="date">`，實際手機外觀由瀏覽器／OS 決定；推播時間輸入使用一般文字鍵盤（可輸入冒號）；真手機鍵盤行為需人工確認。
- 機場清單（16 國家／地區共 142 筆；亞洲僅收 2026 年 12 月冬季班表有定期直飛台灣的機場）與航空公司對照表（129 家）為 repo 內靜態資料，非即時外部清單（Google Flights 無可用的查詢 API）；清單外可手動輸入合法代碼。對照表僅供勾選與顯示名稱，**不限制**不限航空模式可回傳的航空公司。國家搜尋為子字串比對（輸入「德國」會同時命中機場名含「德國」的 LAS；「德國 法蘭克福」可精確選出 FRA）。
- 若網路錯誤發生在 server 完成 commit 之後（回應遺失），client 顯示失敗並保留草稿，但 server 實際已套用；重新整理或「還原變更」可取得 server 現值。
- `PUBLIC_BASE_URL` 必填（合法 `https://` 根網址），缺少或非法時啟動失敗。ngrok 免費方案的瀏覽器警告頁處理見 `web-settings.md` 部署段。
- `GET /explore-flights-price` 僅單一靜態 token 保護（無 per-client 金鑰或鎖定）；token 外洩時更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟。
- Telegram `setMyCommands` 只註冊 `start`／`result`；啟動時註冊失敗記 warning，下次成功時更新。時間一律以 config `timezone` 計算，無個人時區。
- 前端 JS 測試需本機 `node`，未安裝時 skip、其餘 Python 測試不受影響（見 `development.md`）；原生 datepicker 外觀、真手機鍵盤與 Telegram 真裝置按鈕需人工確認。
