# LINE

## 訊息與查詢行為

- 查詢結果為 **1～4 則 Flex carousel**（每則最多 5 個 offer bubble，最多 20 筆），依總價由低到高排序後依序分包（例如 20 筆→5/5/5/5、12 筆→5/5/2、7 筆→5/2、≤5 筆→1 則）；每頁 bubble 含航線、航空公司、去程日期／時間、回程日期、來回總價（TWD）、來源、查詢時間與「查看 Google Flights」按鈕。價格為 Google Flights 來回總價（含稅／費），回程明細以 Google Flights 為準。輪播 altText 為「`TPE ⇄ FUK 低價機票提醒：N 筆，最低 NT$…`」。
- 每則 LINE bot 訊息（歡迎、文字狀態／錯誤、`/result` ACK／結果、每日推播、Flex／carousel、`/help`）的 quick reply 恰為 **2 顆按鈕**，依序：
  1. **立即查詢**：message action，送出 `/result`。
  2. **設定**：URI action `https://`，開啟 `{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`；每則訊息各自簽發一顆綁定該收件 LINE 使用者的新短效 token（10 分鐘、一次性）。
- LINE quick reply 官方僅支援 iOS／Android，桌面版不顯示 quick reply；桌面版可手動輸入 `/help`，回覆的 Flex 訊息含「**開啟設定**」URI 按鈕（同樣帶新簽發短效 token）作為設定入口。`/help` 回覆本身仍附兩顆 quick reply（行動版）。
- 歡迎訊息使用 LINE 專用文案（`LINE_WELCOME_MESSAGE_TEMPLATE`）：顯示該使用者當下有效航線（個人設定覆寫優先，未設定 fallback config，純讀不寫回）、`/result`、`/help`（桌面版取得設定頁連結）與下方「立即查詢」／「設定」按鈕說明；不再列已移除的設定指令。Telegram 使用自己的新歡迎／說明文案與 inline「開啟設定」按鈕（見 `telegram.md`）。
- `/result` 行為不變：同日同有效條件已有快取時直接 reply 回傳（即使已達短時限流也照常回覆）；需要實際查 Google Flights 時先 reply「查詢中，完成後會再傳送結果。」，完成後以 push 送結果（失敗／無結果／額度用盡／限流也以 push）。若 provider 未設定、無有效出發日，或預檢額度已用盡／短時限流已達上限且無快取，直接 reply 對應狀態訊息，不發 ACK。每日額度與短時限流同時成立時，優先回額度用盡訊息。
- 無符合條件時排程不推播、`/result` 回「今日無符合條件的推播內容。」；部分項目查價失敗或無法解析時靜默略過、不顯示警告，仍顯示其他成功結果；全部查詢失敗時排程不推播、`/result` 回「查詢暫時無法完成，請稍後再試。」；額度用盡且無快取時回「查價額度已用盡，請明天再試。」；短時限流且無快取時回「查詢次數過多，請稍後再試。」。網頁查詢的 `no_results` 文案另見 `web-settings.md`（「查無符合條件的機票。」）。
- 每日推播於每位開啟者自訂的本地 HH:MM 到點執行；同一分鐘到點且有效條件相同的使用者共用一次搜尋／結果訊息，不同條件各自搜尋；同日稍早同條件已有成功快取時直接重用、不呼叫 provider、不扣額度。某組失敗或額度用盡不影響其他組；個別使用者推播失敗不影響其他人，當天不重試失敗者；服務未在該分鐘運行、重啟或新開啟／改時間時當日時間已到或已過都**不補推**。

## 指令與設定入口

LINE 沒有原生 slash 指令選單，指令以文字訊息解析（支援前後空白）。LINE 只保留以下兩個文字指令；個人設定改由共用設定網頁完成（操作見 `web-settings.md`）。

| 指令 | 行為 |
| --- | --- |
| `/result` | 立即查詢目前有效設定（流程見上）；參數多於 0 個回「請直接傳送「/result」執行立即查詢。」。 |
| `/help` | 回覆一則 Flex 訊息：內文為設定入口說明，附「開啟設定」URI 按鈕（帶該使用者新簽發的 10 分鐘一次性短效 token，開啟設定頁）；quick reply 仍為 2 顆按鈕。`/help` 帶參數回「請直接傳送「/help」取得設定頁連結。」。 |

### 已移除的舊設定指令／流程

- `/query`（已更名為 `/result`）、`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`（不論有無參數）已從 LINE 移除：收到時**靜默忽略**，不回覆、不改任何設定／推播、不查價、不扣額度或限流，且**不會把寄件者寫入推播登記名單**（在登記前即早退）。Telegram 也已移除 `/query`、`/help` 與同一組設定指令並靜默忽略（見 `telegram.md`）。
- 舊 LINE 日期選擇器 postback（`line_settings:dates_start`、`line_settings:dates_end` 等任何 LINE postback）已移除：靜默忽略、不回覆、不改設定、不查價、不扣額度，也不重新登記寄件者。
- 舊 LINE 互動設定待填狀態（目的地／日期／航空公司新增）與日期選擇器提示已移除；LINE 不再建立待填或快取舊 pending。
- 其餘未知名稱的 slash／文字（例如 `/days`、`/start`、舊中文 slash、一般文字）仍為靜默不回覆；其中被 webhook 接受的一對一文字事件仍依既有規則登記收件者，但不改設定、不查價、不扣額度。
- `/result`、`/help` 與歡迎訊息仍會依既有規則登記該 LINE 使用者；取消追蹤（`unfollow`）靜默移除推播登記並保留個人設定。

## 開放使用、登記與 `.env`

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
PUBLIC_BASE_URL=https://<your-public-domain>
```

- `PUBLIC_BASE_URL` 為必填全域設定（見 `configuration.md`）：必須是合法 `https://` 根網址（無 path／query／fragment，尾端斜線會正規化移除）；缺少或非法時服務啟動失敗。LINE「設定」按鈕、`/help` Flex 按鈕與 Telegram inline URL 按鈕的 URI 皆以它組出。
- 不再有 LINE user allowlist：任何個人 1:1 聊天來源（`source.type == "user"`）的使用者都能使用 `/result`、`/help` 並開啟設定網頁；群組／多人聊天仍靜默忽略。
- 使用者登記：接受的文字訊息、`/result`、`/help`、follow 會把 `(line, userId)` 寫入 SQLite 登記名單（重複不重複、保留首次登記順序、重啟保留）；已移除的舊指令（含 `/query`）與 LINE postback 不登記。`follow` 即使缺 `replyToken`（不送歡迎、記 warning）仍會登記。LINE `unfollow` 會靜默移除該 userId 的推播登記（不推播、不回覆、保留個人搜尋設定、航空公司 override 與每日推播設定）；重新 follow 會重新登記並排在名單末端，若每日推播仍開啟即恢復到點推播（仍不補推、每日最多一次）。
- 舊環境變數 `LINE_ALLOWED_USER_IDS`（空白時依序 fallback `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`）只在資料庫首次啟動時一次性匯入登記名單（與既有登記合併去重），並寫入已匯入旗標；之後修改／清空／移除 env、unfollow 清空或重啟都不會再匯入，也不再用於權限判斷。未設定任何舊 env 不影響開放使用。
- 所有使用者共用 `origin` 與 `config.airlines` 預設，但可透過共用設定網頁各自覆寫 `destination`／日期／航空公司清單／每日推播；LINE 與 Telegram 設定 key 為 `channel:user_id`，互不影響。
- 每日推播對象為「每日推播已開啟且目前在登記名單內」的使用者；只登記未開啟或已 unfollow 者不推播；沒有符合者 `run_daily_search` 回 `no_due_users`、不搜尋。
- LINE push 訊息額度以收件人數計；`/result` 需要爬蟲時多送結果 push（ACK 是 reply；結果可能 1～4 則訊息物件同批送出），也會計入 push 額度。使用者變多時請注意 LINE push 額度。

## 個人設定與 token 儲存

- 個人設定（目的地、航空公司 override、出發／回程日期、每日推播設定）、每人每日已推播狀態、登記名單、短時搜尋事件與設定網頁 token 存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），服務重啟後保留；schema 與資料表細節見 `configuration.md`。
- 設定網頁 token 只存 SHA-256 雜湊：短效 token（10 分鐘、一次性、綁定 `line:<userId>` 或 `telegram:<chat id>`）與長效 token（新簽發 1 天／24 小時、可重複、每次換發獨立新增；既有未過期 token 以原簽發 +24 小時為上限縮短）分別存於 `line_web_short_tokens`、`line_web_long_tokens`；新增表為 additive、不 bump schema version。詳細流程與安全限制見 `web-settings.md`。
- 網頁的「重設個人設定」已改為「還原變更」（只丟棄草稿、重新載入 server 已存值），不再提供清除回預設的 UI；既有的 legacy `POST /api/line-web/reset` 與 `/airlines/reset` 端點僅為相容保留、已 deprecated，網頁不呼叫。Telegram `/reset` 也已移除。
