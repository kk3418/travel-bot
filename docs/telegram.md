# Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）；與 LINE 共用查價管線、當日快取、短時限流與每日額度，每日推播同時送到兩個管道已登記且已開啟每日推播的使用者（由使用者在共用設定網頁開啟）。

```sh
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
```

- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）。
- 只接受私人聊天（`chat.type == "private"`）的任何 chat id；群組／supergroup／頻道／缺少 `chat.type` 的 update 靜默忽略。`/start` 或首次私人訊息會登記 `(telegram, chat id)` 供每日推播，重複不重複、重啟保留。
- Telegram 沒有 unfollow 事件；封鎖 bot 不會自動移除登記，推播失敗只記 log、不影響其他人。
- 個人設定（機票來源 Skyscanner／Google Flights（預設 Skyscanner）、目的地、出發／回程日期、轉機次數上限（未設定＝不限）、航空公司限制（預設不限，勾選「僅限特定航空」才有限制清單）、回傳筆數（5／10／15／20／25，預設 5，適用每日推播與立即查詢等個人查詢）、每日推播開關與時間）透過**共用設定網頁**編輯（見 `web-settings.md`），資料 key 為 `telegram:<chat id>`，與 LINE 的 `line:<userId>` 完全隔離；個人設定（含套用、還原、立即查詢）存 SQLite、重啟保留。Telegram 訊息格式不因來源改變（摘要連結使用該 offer 的 `booking_url`，沿用既有版面）。

## 指令與設定入口

Telegram 提供以下兩個 slash 指令，使用英文指令與繁體中文回覆；設定入口在 `/start` 的 inline URL 按鈕：

| 指令 | 行為 |
| --- | --- |
| `/result` | 立即查詢目前設定；參數多於 0 個回「請直接傳送「/result」執行立即查詢。」。查詢結果、ACK、push、快取、額度與限流流程與 LINE 相同。`/result@botname` 後綴在私人聊天亦會剝除辨識。 |
| `/start` | 私人聊天首次或重複開啟 bot 的歡迎訊息：顯示該 chat 當下有效航線（個人設定覆寫優先、未設定 fallback config，純讀不寫回）、支援的國家／地區（由目的地機場清單的 `country` 去重依序整理，16 個、不含台灣）、引導 `/result`，並附 inline URL 按鈕「**開啟設定**」與新短效 token（`{PUBLIC_BASE_URL}/line/settings#token=<短效 token>`，綁定 `telegram:<chat id>`、10 分鐘、一次性）。`/start@botname` 後綴亦接受。 |

- 啟動 polling 時自動呼叫 `setMyCommands` 註冊 `start`、`result` 兩個指令（繁中描述；`start`「開始使用與查看指令說明」、`result`「立即查詢」）；失敗只記 warning、不影響 polling，下次成功時更新選單。
- 按「開啟設定」按鈕會開啟與 LINE 相同的單頁設定網頁；短效 token 換發為 **7 天（168 小時）**有效、可重複使用的長效 token（有效期為簽發後 7 天），網頁 API 以 token 綁定的 `telegram:<chat id>` 讀寫該聊天室的個人設定，不影響其他 Telegram／LINE 使用者。詳見 `web-settings.md`。
- Telegram 用戶端不支援由 bot 把指令自動填入訊息輸入框；點選選單指令或訊息內的 `/result` 等指令文字仍會立即送出（平台行為）。

## 其他訊息與 callback

- `/result`、`/start` 與其他接受的個人文字訊息會登記收件者；未支援的指令與文字不回覆、不改設定、不查價、不扣額度、不建立待填。
- 任何 `callback_query` 僅以 `answerCallbackQuery` 回應（避免用戶端一直轉圈），不編輯訊息、不改鍵盤、不改設定、不建立待填、不登記收件者；`answerCallbackQuery` 失敗只記 warning、不影響其他更新。`getUpdates` 的 `allowed_updates` 同時接收 `message` 與 `callback_query`。

## 呈現與共用管線

- 查詢結果與每日推播最多 25 筆、分成最多 5 則訊息（每則最多 5 筆）；每位使用者的每日推播與立即查詢都依個人「回傳筆數」設定只取最便宜前 N 筆（5→1 則、10→2 則、15→3 則、20→4 則、25→5 則，預設 5；`/explore-flights-price` HTTP API 無個人設定維持最多 25 筆）；每筆結果為精簡摘要（出發日、航空公司、來回總價），摘要行本身為訊息內可點連結（`parse_mode="HTML"` 的 `<a href="…">`，連到該筆 booking URL），明細（航線、去程時間／時長、回程日；來源有回傳回程起降時間／時長時顯示 `回程 {日期}｜{HH:MM}–{HH:MM}（時長）`，沒有時只顯示回程日期，三管道格式一致）收在 `<blockquote expandable>` 預設收合；`stops>=1`（實際去程轉機次數）在標題「✈️ 低價機票提醒」後加上 `<code>轉機 N 次</code>` 小標籤（例如「轉機 1 次」「轉機 2 次」），`stops=0` 直飛不顯示；共享班號在航空公司行銷名稱顯示於摘要，標題另加 `<code>承攬：承攬名稱</code>` tag（可與轉機 tag 同時出現）；每日推播與立即查詢共用相同 compose。不顯示 URL，也不附 inline URL 按鈕；每則訊息渲染後維持 ≤4096 字元（單筆或整頁超限時先以精簡 tag「承攬」重組，仍超限才由尾端略過無法容納的優惠）。無失敗日期警告註記。
- 每日額度全域共用；Telegram 去重使用 `getUpdates` 的 `update_id` offset（啟動時從 SQLite 還原），回應遺失或極窄窗 crash 仍可能重複一次，與 LINE at-least-once 限制相同。`getUpdates` 的 HTTP read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）；callback 以 `answerCallbackQuery` 回應，錯誤只記 warning、不影響其他使用者。
- 時間一律以 config `timezone` 計算本地時間（每日推播 `start_date` 規則與網頁相同），無個人時區。
