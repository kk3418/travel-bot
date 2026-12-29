# Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）；與 LINE 共用查價管線、當日快取與 per-user 限流（見 `overview.md`），每日推播同時送到兩個管道已登記且已開啟的使用者。

- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）。
- 只接受私人聊天（`chat.type == "private"`）；群組／supergroup／頻道／缺 `chat.type` 的 update 靜默忽略。`/start` 或首次私人訊息登記 `(telegram, chat id)` 供每日推播（去重、重啟保留）。
- Telegram 沒有 unfollow 事件；封鎖 bot 不會自動移除登記，推播失敗只記 log、不影響其他人。
- 個人設定透過**共用設定網頁**編輯（見 `web-settings.md`），資料 key 為 `telegram:<chat id>`，與 LINE 完全隔離。

## 指令與設定入口

Telegram 提供兩個 slash 指令（英文指令、繁中回覆）；**每一則 bot 送出的訊息**（welcome、`/result` ACK／結果／狀態錯誤、每日推播、錯誤狀態）都附 inline URL 按鈕「**開啟設定**」（`{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`，綁定 `telegram:<chat id>`）。每則訊息各自在**送出當下**簽發新的 10 分鐘、一次性短效 token（只存 SHA-256 雜湊）；按下按鈕只開啟已存在的 token URL 並換發 7 天長效 token，不會重新簽短效 token。長效 token 過期後，按任一近期 bot 訊息的「開啟設定」即可重新換發。

| 指令 | 行為 |
| --- | --- |
| `/result` | 立即查詢目前設定；帶參數回「請直接傳送「/result」執行立即查詢。」。查詢、ACK、push、快取與限流流程與 LINE 相同（見 `line.md`）；ACK、結果與狀態訊息都附「開啟設定」inline URL 按鈕。`/result@botname` 後綴亦接受。 |
| `/start` | 歡迎訊息：顯示該 chat 當下有效航線（個人設定優先、未設定 fallback config，純讀不寫回）、支援的國家／地區（16 個、不含台灣）、引導 `/result`；歡迎訊息同樣附「開啟設定」inline URL 按鈕（由 adapter 於送出當下簽發新短效 token）。`/start@botname` 亦接受。 |

- 啟動 polling 時自動 `setMyCommands` 註冊 `start`「開始使用與查看指令說明」、`result`「立即查詢」；失敗記 warning、不影響 polling，下次成功時更新選單。
- 「開啟設定」開啟與 LINE 相同的設定網頁；token 換發與認證見 `web-settings.md`。
- Telegram 用戶端不支援由 bot 把指令填入輸入框；點選選單或訊息內的指令文字會立即送出（平台行為）。

## 其他訊息與 callback

- `/result`、`/start` 與其他接受的個人文字訊息會登記收件者；未支援的指令與文字不回覆、不改設定、不查價、不計限流（無回覆因此也無訊息按鈕；可從任一近期 bot 訊息取得新連結）。
- 任何 `callback_query` 僅以 `answerCallbackQuery` 回應（避免用戶端轉圈），不編輯訊息、不改設定、不登記；失敗只記 warning。`getUpdates` 的 `allowed_updates` 同時接收 `message` 與 `callback_query`。

## 呈現與共用管線

- 查詢結果與每日推播最多 25 筆、分成最多 5 則訊息（每則最多 5 筆）；個人「回傳筆數」截取規則見 `overview.md` compose 段（5→1 則 … 25→5 則）。每筆為精簡摘要（出發日、航空公司、來回總價），摘要行為訊息內可點連結（`parse_mode="HTML"` 的 `<a href>` 連到 booking URL），明細（航線、去程時間／時長、回程日；來源有回程起降時間／時長時顯示回程行，格式見 `overview.md` compose 段，三管道一致）收在 `<blockquote expandable>` 預設收合；`stops>=1` 在標題「✈️ 低價機票提醒」後加 `<code>轉機 N 次</code>`，共享班號另加 `<code>承攬：承攬名稱</code>` tag。不顯示 booking URL 文字；每則訊息（含每頁 carousel 與各狀態訊息）都附一顆 inline URL 按鈕「**開啟設定**」（`reply_markup.inline_keyboard`，URL 為 `{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`，每則各自於送出當下簽發新短效 token）；每則訊息渲染後 ≤4096 字元（超限先以精簡 tag「承攬」重組，仍超限才由尾端略過）。無失敗日期警告註記。
- Telegram 去重使用 `getUpdates` 的 `update_id` offset（啟動時從 SQLite 還原），回應遺失或極窄窗 crash 仍可能重複一次，與 LINE at-least-once 限制相同。read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）。
- 時間一律以 config `timezone` 計算本地時間（每日推播 `start_date` 規則與網頁相同），無個人時區。
