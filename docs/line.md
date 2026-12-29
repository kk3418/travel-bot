# LINE

## 訊息與查詢行為

- 查詢結果為 **1～5 則 Flex carousel**（每則最多 5 個 offer bubble，最多 25 筆），依總價由低到高排序後依序分包（例如 25 筆→5/5/5/5/5、20 筆→5/5/5/5、12 筆→5/5/2、7 筆→5/2、≤5 筆→1 則）；每頁 bubble 含航線、航空公司、去程日期／時間／時長、回程日期（來源有回傳回程起降時間／時長時一併顯示 `回程 {日期}｜{HH:MM}–{HH:MM}（時長）`；沒有時只顯示回程日期）、來回總價（TWD）、來源、查詢時間（`YYYY-MM-DD HH:MM`，24 小時制、保留 `queried_at` 自身時區日期時間，不顯示秒／微秒／ISO `T`／時區）與連結按鈕（依該使用者選擇的來源／offer `source` 顯示：Google Flights →「查看 Google Flights」、Skyscanner →「查看 Skyscanner」；免責文案同步為「回程航班明細以 {來源} 為準」）。查詢依個人設定 `source`（Skyscanner／Google Flights，預設 Skyscanner）與 `max_stops`（未設定／`null`＝不限、`0` 直飛、`1` 最多轉機 1 次、`2` 最多轉機 2 次）單次查詢，不再有直飛→轉機 fallback；`stops>=1` 的 bubble 標題旁顯示「轉機 N 次」小標籤（實際去程轉機次數），`stops=0` 直飛不顯示；共享班號在航空公司行銷名稱外另顯示「承攬：承攬名稱」tag（可與轉機 tag 同時出現；空間不足時該頁先降級為精簡 tag「承攬」重組，仍超限才依既有規則略過尾端）；每位使用者依個人「回傳筆數」設定（5／10／15／20／25，預設 5）於每日推播、立即查詢／LINE／Telegram `/result` 與設定頁查詢都只取最便宜前 N 筆、每則仍最多 5 筆（N=25 最多 5 則；`/explore-flights-price` HTTP API 無個人設定維持最多 25 筆），同條件不同 N 共用一次搜尋但各自組合訊息；每日推播與立即查詢共用相同 compose。價格為所選來源（Google Flights／Skyscanner）的來回總價（含稅／費），回程明細以該來源為準。輪播 altText 為「`TPE ⇄ FUK 低價機票提醒：N 筆，最低 NT$…`」。
- 每則 LINE bot 訊息（歡迎、文字狀態／錯誤、`/result` ACK／結果、每日推播、Flex／carousel、`/help`）的 quick reply 恰為 **2 顆按鈕**，依序：
  1. **立即查詢**：message action，送出 `/result`。
  2. **設定**：URI action `https://`，開啟 `{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`；每則訊息各自簽發一顆綁定該收件 LINE 使用者的新短效 token（10 分鐘、一次性）。
- LINE quick reply 官方僅支援 iOS／Android，桌面版不顯示 quick reply；桌面版可手動輸入 `/help`，回覆的 Flex 訊息含「**開啟設定**」URI 按鈕（同樣帶新簽發短效 token）作為設定入口。`/help` 回覆本身仍附兩顆 quick reply（行動版）。
- 歡迎訊息使用 LINE 專用文案（`LINE_WELCOME_MESSAGE_TEMPLATE`）：顯示該使用者當下有效航線（個人設定覆寫優先，未設定 fallback config，純讀不寫回）、支援的國家／地區（由目的地機場清單的 `country` 去重依序整理，16 個、不含台灣）、`/result`、`/help`（桌面版取得設定頁連結）與下方「立即查詢」／「設定」按鈕說明；Telegram 使用歡迎訊息（同樣含支援的國家／地區行）與 inline「開啟設定」按鈕（見 `telegram.md`）。
- `/result` 行為：同日同有效條件（含來源）已有快取時直接 reply 回傳（即使已達短時限流也照常回覆）；需要實際查所選 provider（Google Flights／Skyscanner）時先 reply「查詢中，完成後會再傳送結果。」，完成後以 push 送結果（失敗／無結果／額度用盡／限流也以 push）。若 provider 未設定、無有效出發日，或預檢額度已用盡／短時限流已達上限且無快取，直接 reply 對應狀態訊息，不發 ACK。每日額度與短時限流同時成立時，優先回額度用盡訊息。每次 cache miss 依有效 `max_stops` 只呼叫 provider 一次，計 1 次額度與限流（無直飛→轉機 fallback 的第二次呼叫）；無結果直接回 `quota_exhausted`／`rate_limited` 等既有狀態訊息。
- 無符合條件時排程不推播、`/result` 回「今日無符合條件的推播內容。」；部分項目查價失敗或無法解析時靜默略過、不顯示警告，仍顯示其他成功結果；全部查詢失敗時排程不推播、`/result` 回「查詢暫時無法完成，請稍後再試。」；額度用盡且無快取時回「查價額度已用盡，請明天再試。」；短時限流且無快取時回「查詢次數過多，請稍後再試。」。網頁查詢的 `no_results` 文案另見 `web-settings.md`（「查無符合條件的機票。」）。
- 每日推播於每位開啟者自訂的本地 HH:MM 到點執行；同一分鐘到點且有效條件相同的使用者共用一次搜尋／結果訊息，不同條件各自搜尋；同日稍早同條件已有成功快取時直接重用、不呼叫 provider、不扣額度。某組失敗或額度用盡不影響其他組；個別使用者推播失敗不影響其他人，當天不重試失敗者；服務未在該分鐘運行、重啟或新開啟／改時間時當日時間已到或已過都**不補推**。

## 指令與設定入口

LINE 沒有原生 slash 指令選單，指令以文字訊息解析（支援前後空白）。LINE 提供以下兩個文字指令；個人設定在共用設定網頁完成（操作見 `web-settings.md`）。

| 指令 | 行為 |
| --- | --- |
| `/result` | 立即查詢目前有效設定（流程見上）；參數多於 0 個回「請直接傳送「/result」執行立即查詢。」。 |
| `/help` | 回覆一則 Flex 訊息：內文為設定入口說明，附「開啟設定」URI 按鈕（帶該使用者新簽發的 10 分鐘一次性短效 token，開啟設定頁）；quick reply 仍為 2 顆按鈕。`/help` 帶參數回「請直接傳送「/help」取得設定頁連結。」。 |

### 其他訊息與 postback

- 個人 1:1 聊天中的一般文字訊息與未知指令不回覆、不改設定、不查價、不扣額度；被接受的文字事件會登記收件者。
- 任何 LINE postback 靜默忽略：不回覆、不改設定、不查價、不扣額度，也不登記寄件者。
- `/result`、`/help` 與歡迎訊息／follow 會依規則登記該 LINE 使用者；取消追蹤（`unfollow`）靜默移除推播登記並保留個人設定。

## 開放使用、登記與 `.env`

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
PUBLIC_BASE_URL=https://<your-public-domain>
```

- `PUBLIC_BASE_URL` 為必填全域設定（見 `configuration.md`）：必須是合法 `https://` 根網址（無 path／query／fragment，尾端斜線會正規化移除）；缺少或非法時服務啟動失敗。LINE「設定」按鈕、`/help` Flex 按鈕與 Telegram inline URL 按鈕的 URI 皆以它組出。
- 任何個人 1:1 聊天來源（`source.type == "user"`）的使用者都能使用 `/result`、`/help` 並開啟設定網頁；群組／多人聊天仍靜默忽略。
- 使用者登記：接受的文字訊息、`/result`、`/help`、follow 會把 `(line, userId)` 寫入 SQLite 登記名單（重複不重複、保留首次登記順序、重啟保留）；postback 不登記。`follow` 即使缺 `replyToken`（不送歡迎、記 warning）仍會登記。LINE `unfollow` 會靜默移除該 userId 的推播登記（不推播、不回覆、保留個人搜尋設定、航空公司 override 與每日推播設定）；重新 follow 會重新登記並排在名單末端，若每日推播仍開啟即恢復到點推播（仍不補推、每日最多一次）。
- 所有使用者共用 config 的 `origin` 與 `destination` 預設；查詢**預設不限航空公司**，僅在共用設定網頁勾選「僅限特定航空」並選取清單時才限制航空公司（`config.json` 已無 `airlines`）。可透過共用設定網頁各自覆寫 `destination`／日期／航空公司限制／每日推播；LINE 與 Telegram 設定 key 為 `channel:user_id`，互不影響。
- 每日推播對象為「每日推播已開啟且目前在登記名單內」的使用者；只登記未開啟或已 unfollow 者不推播；沒有符合者 `run_daily_search` 回 `no_due_users`、不搜尋。
- LINE push 訊息額度以收件人數計；`/result` 需要爬蟲時多送結果 push（ACK 是 reply；結果可能 1～5 則訊息物件同批送出），也會計入 push 額度。使用者變多時請注意 LINE push 額度。

## 個人設定與 token 儲存

- 個人設定（目的地、航空公司限制 override（預設不限）、出發／回程日期、轉機次數上限（未設定＝不限）、回傳筆數（5／10／15／20／25，預設 5，適用所有個人查詢）、每日推播開關／時間）、每人每日已推播狀態、登記名單、短時搜尋事件與設定網頁 token 存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），服務重啟後保留；舊版個人航空公司清單於新版首次啟動一次性清除；schema 與資料表細節見 `configuration.md`。
- 設定網頁 token 只存 SHA-256 雜湊：短效 token（10 分鐘、一次性、綁定 `line:<userId>` 或 `telegram:<chat id>`）與長效 token（每次簽發 7 天／168 小時、可重複、每次換發獨立新增；有效期為簽發後 7 天）分別存於 `line_web_short_tokens`、`line_web_long_tokens`；詳細流程與安全限制見 `web-settings.md`。
- 設定網頁提供「還原變更」：丟棄未套用草稿並重新載入 server 已存值；不提供清除所有設定回預設的 UI（航空公司限制可取消勾選「僅限特定航空」後套用清除回不限）。
