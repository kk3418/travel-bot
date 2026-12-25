# Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）；與 LINE 共用查價管線、當日快取、短時限流與每日額度，每日推播同時送到兩個管道已登記且已開啟每日推播的使用者（由使用者在共用設定網頁開啟）。

```sh
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
```

- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）。
- 不再有 Telegram allowlist：只接受私人聊天（`chat.type == "private"`）的任何 chat id；群組／supergroup／頻道／缺少 chat.type 的 update 靜默忽略。`/start` 或首次私人訊息會登記 `(telegram, chat id)` 供每日推播，重複不重複、重啟保留。
- 舊 `TELEGRAM_ALLOWED_CHAT_IDS` 只在資料庫首次啟動時一次性匯入登記名單，之後不再用於權限或推播名單。Telegram 沒有 unfollow 事件；封鎖 bot 不會自動移除登記，推播失敗只記 log、不影響其他人。
- 個人設定（目的地、出發／回程日期、航空公司清單、每日推播開關與時間）改由**共用設定網頁**編輯（見 `web-settings.md`），資料 key 為 `telegram:<chat id>`，與 LINE 的 `line:<userId>` 完全隔離；個人設定（含套用、還原、立即查詢）存 SQLite、重啟保留。

## 指令與設定入口

Telegram 只保留以下兩個 slash 指令，使用英文指令與繁體中文回覆；設定入口在 `/start` 的 inline URL 按鈕（`/help` 已移除）：

| 指令 | 行為 |
| --- | --- |
| `/result` | 立即查詢目前設定；參數多於 0 個回「請直接傳送「/result」執行立即查詢。」。查詢結果、ACK、push、快取、額度與限流流程與既有一致。`/result@botname` 後綴在私人聊天亦會剝除辨識。 |
| `/start` | 私人聊天首次或重複開啟 bot 的歡迎訊息：顯示該 chat 當下有效航線（個人設定覆寫優先、未設定 fallback config，純讀不寫回）、引導 `/result`，並附 inline URL 按鈕「**開啟設定**」與新短效 token（`{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`，綁定 `telegram:<chat id>`、10 分鐘、一次性）。`/start@botname` 後綴維持既有處理。 |

- 啟動 polling 時自動呼叫 `setMyCommands` 只註冊 `start`、`result` 兩個指令（繁中描述；`start`「開始使用與查看指令說明」、`result`「立即查詢」）；失敗只記 warning、不影響 polling，下次成功更新前舊選單可能暫留（舊指令已被靜默忽略）。`help`、`query` 不再註冊。
- 按「開啟設定」按鈕會開啟與 LINE 相同的單頁設定網頁；短效 token 換發為 **24 小時（1 天）**有效、可重複使用的長效 token（既有未過期 token 也以原簽發時間 +24 小時為上限），網頁 API 以 token 綁定的 `telegram:<chat id>` 讀寫該聊天室的個人設定，不影響其他 Telegram/LINE 使用者。詳見 `web-settings.md`。
- Telegram 用戶端不支援由 bot 把指令自動填入原本訊息輸入框；點選選單指令或訊息內的 `/result` 等指令文字仍會立即送出（平台行為）。

## 已移除的設定指令與舊流程

- `/query`（已更名為 `/result`）、`/help`、`/destination`、`/dates`、`/airlines`、`/notify`、`/reset`（不論有無參數或 `@botname` 後綴）與舊 Reply keyboard 送出的相同指令文字、舊日期 Reply keyboard 按鈕送出的 `YYYY-MM-DD` 日期文字全部移除：收到時**靜默忽略**，不回覆、不改任何個人設定或推播、不查價、不扣額度、不建立待填狀態，且**不會把寄件者寫入推播登記名單**（在登記前即早退）。
- 舊 inline 月曆／設定按鈕 callback（導覽、日期、noop 等任何 `callback_query`）只以 `answerCallbackQuery` 回應（避免用戶端一直轉圈），不編輯訊息、不改鍵盤、不改設定、不建立待填、不登記收件者；`answerCallbackQuery` 失敗只記 warning、不影響其他更新。`getUpdates` 的 `allowed_updates` 維持同時接收 `message` 與 `callback_query`，讓舊訊息上的按鈕仍能被安全忽略。
- 舊待填流程、ForceReply、Reply keyboard、inline 月曆與航空公司選單程式碼均已移除；Telegram 不再產生任何設定鍵盤／月曆。一般文字訊息（非指令）不會修改設定、不建立待填；未知指令維持靜默忽略。`/result`、`/start` 與其他被接受的一對一訊息仍依既有規則登記收件者；已移除的 `/query`、`/help` 不登記。

## 呈現與共用管線

- 查詢結果與每日推播最多 20 筆、分成最多 4 則訊息（每則最多 5 筆）；每筆結果為精簡摘要（出發日、航空公司、來回總價），摘要行本身為訊息內可點連結（`parse_mode="HTML"` 的 `<a href="…">`，連到該筆 booking URL），明細（航線、去程時間／時長、回程日）收在 `<blockquote expandable>` 預設收合；不另外顯示原始 URL，也不附 inline URL 按鈕；每則訊息渲染後維持 ≤4096 字元（超出由尾端略過無法容納的優惠）。無失敗日期警告註記。
- 每日額度全域共用；Telegram 去重使用 `getUpdates` 的 `update_id` offset（啟動時從 SQLite 還原），回應遺失或極窄窗 crash 仍可能重複一次，與 LINE at-least-once 限制相同。`getUpdates` 的 HTTP read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）；callback 以 `answerCallbackQuery` 回應，錯誤只記 warning、不影響其他使用者。
- 時間一律以 config `timezone` 計算本地時間（每日推播 `start_date` 規則與網頁相同），無個人時區。
