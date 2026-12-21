# Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）；與 LINE 共用查價管線、當日快取、短時限流與每日額度，每日推播同時送到兩個管道已登記且已開啟 `/notify` 的使用者。

```sh
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
```

- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）。
- 不再有 Telegram allowlist：只接受私人聊天（`chat.type == "private"`）的任何 chat id；群組／supergroup／頻道／缺少 chat.type 的 update 靜默忽略。`/start` 或首次私人訊息會登記 `(telegram, chat id)` 供每日推播，重複不重複、重啟保留。
- 舊 `TELEGRAM_ALLOWED_CHAT_IDS` 只在資料庫首次啟動時一次性匯入登記名單，之後不再用於權限或推播名單。Telegram 沒有 unfollow 事件；封鎖 bot 不會自動移除登記，推播失敗只記 log、不影響其他人。
- Telegram 使用英文 slash 指令，個人設定與 LINE 獨立（`telegram:<chat id>`），語意與 LINE 對應指令相同：
  - `/query`：立即查詢目前設定
  - `/destination [3碼IATA]`：查看或設定目的地
  - `/airlines`：查看或設定航空公司清單（互動按鈕：`/airlines toggle <代碼>`、`/airlines add`、`/airlines reset`）
  - `/dates [出發日] [回程日]`：查看或設定出發日與回程日
  - `/notify [HH:MM|off]`：查看或設定每日推播（開啟需直接帶 HH:MM；`/notify` 無參數只查狀態、`/notify off` 關閉）
  - `/reset`：清除個人設定，回復預設（同時關閉每日推播並清除時間與當日已推狀態）
  - `/start`：歡迎訊息與指令清單
- 啟動 polling 時自動呼叫 `setMyCommands` 註冊 7 個英文指令與繁中描述的選單（start、query、dates、destination、airlines、notify、reset；輸入 `/` 或按選單可點選），失敗只記 warning、不影響 polling；群組指令 `@botname` 後綴自動剝除；舊中文 slash、`/days` 與未知指令（含 `/help`）靜默。
- 不帶參數的設定指令為互動式（同訊息帶參數如 `/destination FUK`、`/dates 2027-02-08 2027-02-15` 仍直接設定）：
  - `/destination`：回覆目前有效值與輸入格式並附 `ForceReply`；下一則訊息視為輸入，成功更新、失敗回錯誤並清除待填。
  - `/airlines`：回覆目前清單並附 Reply keyboard 文字按鈕（`/airlines toggle <代碼>`、`/airlines add`、`/airlines reset`）；`/airlines add` 後以 `ForceReply` 提示下一則輸入 2 碼代碼，成功更新、非法清除待填；不可清空。
  - `/dates`：出發日以 **Inline 月曆鍵盤**（`reply_markup.inline_keyboard`）呈現，初始為今天所在月份、每週從星期日開始、上／下月按鈕可切換月份；可選日期為今天起至今天 +12 個日曆月（該月無同日夾月底），超出範圍的日期與前後空白格為不可操作按鈕、點擊只回答 callback 並忽略；點擊有效日期後移除舊月曆並顯示出發日起 14 天的回程日 Reply keyboard 按鈕（出發日提示階段仍可手動輸入任意合法且今天起的 `YYYY-MM-DD`，不受 +12 個月限制）。回程日維持出發日起 14 天 Reply keyboard（手動可輸入任意不早於出發日的日期，無 14 天上限；回程日階段使用出發日提示的舊月曆按鈕會被忽略）；回程日驗證成功才寫入，成功／失敗皆清待填並移除鍵盤（入口提示前已選日期期間的 slash 取消或手動輸入出發日時不額外編輯舊訊息，舊 inline 月曆按鈕若殘留，過期 callback 只被回答、不改狀態）。Telegram Bot API 的 `reply_markup` 沒有原生下拉選單或日期選擇器；Widgets 只支援按鈕（`select`／`input` 被移除）、Rich Messages 也沒有 `select`（2026-12-19／21 查證 Bot API 10.5 官方文件：`sendMessage`、`KeyboardButton`／`InlineKeyboardButton`、Rich Messages 見 https://core.telegram.org/bots/api、Widgets 見 https://core.telegram.org/bots/widgets），因此出發日採 inline 月曆按鈕、回程日維持 Reply keyboard＋手動輸入。
  - `/notify`：直接指令、不進入待填；`/notify` 查狀態、`/notify HH:MM` 開啟並設定、`/notify off` 關閉；非法時間回錯誤且不改設定。
  - 待填規則與 LINE 相同（每 chat 一筆、記憶體、slash 取消、失敗清除）；項目按鈕與 Telegram ForceReply 皆為 Telegram 專用，不會出現在 LINE。
  - Telegram 用戶端不支援由 bot 把指令自動填入原本訊息輸入框；點選選單指令或訊息內的 `/query` 等指令文字仍會立即送出（平台行為）。
- 呈現：查詢結果與每日推播最多 20 筆、分成最多 4 則訊息（每則最多 5 筆）；每筆結果為精簡摘要（出發日、航空公司、來回總價），摘要行本身為訊息內可點連結（`parse_mode="HTML"` 的 `<a href="…">`，連到該筆 booking URL），明細（航線、去程時間／時長、回程日）收在 `<blockquote expandable>` 預設收合；不另外顯示原始 URL，也不附 inline URL 按鈕；每則訊息渲染後維持 ≤4096 字元（超出由尾端略過無法容納的優惠）。無失敗日期警告註記。
- 每日額度全域共用；Telegram 去重使用 `getUpdates` 的 `update_id` offset（啟動時從 SQLite 還原），回應遺失或極窄窗 crash 仍可能重複一次，與 LINE at-least-once 限制相同。`getUpdates` 的 `allowed_updates` 同時接收 `message` 與 `callback_query`（inline 月曆按鈕事件），HTTP read timeout 大於長輪詢 timeout（預設 50 秒，read 60 秒）；callback 以 `answerCallbackQuery` 回應並以 `editMessageReplyMarkup` 換月／清除鍵盤，錯誤只記 warning、不影響其他使用者。
