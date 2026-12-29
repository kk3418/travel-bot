# LINE

## 訊息與查詢行為

- 查詢結果為 **1～5 則 Flex carousel**（每則最多 5 個 offer bubble，最多 25 筆），依總價由低到高分包（例如 12 筆→5/5/2、≤5 筆→1 則）；每頁 bubble 含航線、航空公司、去程日期／時間／時長、回程日期（來源有回程起降時間／時長時一併顯示回程行，格式見 `overview.md` compose 段）、來回總價（TWD）、來源、查詢時間（`YYYY-MM-DD HH:MM`，24 小時制，不顯示秒／時區）與連結按鈕（依 offer `source` 顯示「查看 Google Flights」／「查看 Skyscanner」，免責文案「來回總價含稅／費，回程航班明細以 {來源} 為準」）。回傳筆數截取、轉機與承攬 tag、空間不足的降級規則見 `overview.md` compose 段；每日推播與立即查詢共用相同 compose。輪播 altText 為「`TPE ⇄ FUK 低價機票提醒：N 筆，最低 NT$…`」。
- 每則 LINE bot 訊息（歡迎、文字狀態／錯誤、`/result` ACK／結果、每日推播、Flex、`/help`）的 quick reply 恰為 **2 顆按鈕**：
  1. **立即查詢**：message action，送出 `/result`。
  2. **設定**：URI action，開啟 `{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`；每則訊息各自在**送出當下**簽發新短效 token（10 分鐘、一次性、只存雜湊）；使用者按下按鈕只是開啟已存在的 token URL 並換發長效 token，不會重新簽短效 token。
- **常駐底部選單（rich menu）**：服務啟動時以 Messaging API 自動建立並設為預設（冪等：以固定名稱 `travelbot-settings-menu` 查詢，存在則重用並重新設為預設，不存在才建立、上傳圖片、設預設）。尺寸 2500×843（寬×高），`selected:true` 預設展開、chatBarText「選單」，兩格與既有 quick reply 語意一致：
  1. **立即查詢**（左半）：message action 送 `/result`。
  2. **設定**（右半）：message action 送 `/help`；bot 收到後以既有 `/help` 流程回覆 Flex（含當下新簽「開啟設定」URI 按鈕與兩顆 quick reply），再點「開啟設定」開啟設定頁。
  即使 bot 尚未回覆，常駐 rich menu 仍顯示（行動版）。Provisioning 失敗（API／圖片上傳／設預設）只記 warning、不阻擋服務啟動；新建後上傳或設預設失敗會盡力 DELETE 清掉孤兒，既有同名 rich menu 不會被刪除（同名既有直接重用、不更新圖片；要換圖需先人工刪除同名 rich menu 或調整名稱）。圖片資產為 `travelbot/bot/assets/line_rich_menu.png`。
- LINE quick reply 官方僅支援 iOS／Android；桌面版輸入 `/help`，回覆的 Flex 訊息含「**開啟設定**」URI 按鈕（同樣帶新短效 token）作為設定入口。`/help` 回覆本身仍附兩顆 quick reply（行動版）。LINE for PC 也不顯示 rich menu，桌面版仍以 `/help` Flex 作為入口（限制見 `known-limitations.md`）。
- 歡迎訊息（`LINE_WELCOME_MESSAGE_TEMPLATE`）：顯示該使用者當下有效航線（個人設定優先，未設定 fallback config，純讀不寫回）、支援的國家／地區（由機場清單 `country` 去重整理，16 個、不含台灣）、`/result`、`/help` 與按鈕說明。
- `/result` 行為：同日同有效條件已有快取時直接 reply（即使該使用者已達限流也照常回覆）；需要實際查 provider 時先 reply「查詢中，完成後會再傳送結果。」，完成後以 push 送結果（失敗／無結果／限流也以 push）。若 provider 未設定、無有效出發日，或預檢該使用者的限流視窗已達上限且無快取，直接 reply 對應狀態訊息、不發 ACK。
- 無符合條件時排程不推播、`/result` 回「今日無符合條件的推播內容。」；部分查價失敗靜默略過、仍顯示其他成功結果；全部失敗時排程不推播、`/result` 回「查詢暫時無法完成，請稍後再試。」；該使用者限流中且無快取回「查詢次數過多，請稍後再試。」。
- 每日推播於每位開啟者自訂的本地 HH:MM 到點執行；同一分鐘到點且有效條件相同的使用者共用一次搜尋，不同條件各自搜尋；同日同條件已有成功快取時直接重用。某組失敗不影響其他組；個別使用者推播失敗不影響其他人，同一 slot 不重試；改設定到今天稍後的時刻會再推（去重規則見 `overview.md` 服務組成），**不補推**。

## 指令與設定入口

LINE 沒有原生 slash 指令選單，指令以文字訊息解析（支援前後空白）。個人設定在共用設定網頁完成（見 `web-settings.md`）。常駐 rich menu 的「立即查詢」「設定」分別送出 `/result`、`/help`，與直接傳送指令相同。

| 指令 | 行為 |
| --- | --- |
| `/result` | 立即查詢目前有效設定（流程見上）；帶參數回「請直接傳送「/result」執行立即查詢。」。 |
| `/help` | 回覆 Flex 訊息：設定入口說明＋「開啟設定」URI 按鈕（帶新簽發短效 token）；帶參數回「請直接傳送「/help」取得設定頁連結。」。 |

### 其他訊息與 postback

- 個人 1:1 聊天中的一般文字與未知指令不回覆、不改設定、不查價、不計限流；被接受的文字事件會登記收件者。
- 任何 LINE postback 靜默忽略（不回覆、不改設定、不登記）。
- `/result`、`/help` 與歡迎訊息／follow 會登記該使用者；`unfollow` 靜默移除推播登記並保留個人設定。

## 開放使用、登記與 `.env`

- `LINE_CHANNEL_SECRET`／`LINE_CHANNEL_ACCESS_TOKEN` 必填；`PUBLIC_BASE_URL` 為必填全域設定（見 `configuration.md`）。
- 任何個人 1:1 聊天來源（`source.type == "user"`）皆可使用；群組／多人聊天靜默忽略。
- 使用者登記：接受的文字訊息、`/result`、`/help`、follow 會把 `(line, userId)` 寫入 SQLite 登記名單（去重、保留首次順序、重啟保留）；postback 不登記。`follow` 即使缺 `replyToken`（不送歡迎、記 warning）仍會登記。`unfollow` 移除推播登記、保留個人設定；重新 follow 重新登記（排名單末端），每日推播仍開啟即恢復到點推播（不補推）。
- 每日推播對象為「已開啟且在登記名單內」的使用者；沒有符合者 `run_daily_search` 回 `no_due_users`、不搜尋。
- LINE push 訊息額度以收件人數計；`/result` 需要爬蟲時結果以 push 送出（可能 1～5 則同批），也計入 push 額度。

## 個人設定與 token 儲存

個人設定、每日已推播狀態、登記名單與設定網頁 token 存 SQLite（key 為 `channel:user_id`），重啟保留；schema 與遷移見 `configuration.md`，token 流程與安全限制見 `web-settings.md`。
