# 低價機票提醒 Bot（LINE + Telegram）

## 總覽

- 預設搜尋一條來回航線；出發地、預設目的地與航空公司預設清單在 `config.json`，另提供 token 保護的 `GET /explore-flights-price` JSON 查詢。每日推播改為每位使用者自行用 `/notify HH:MM` 開啟（**預設關閉**），時間為 24 小時制 HH:MM，於 config `timezone`（預設 Asia/Taipei）到點推播。
- 每日推播用 fast-flights 查 Google Flights 來回票價，把符合條件的航班依總價排序取最便宜前 20 筆推播到已開啟每日推播且仍在登記名單的 LINE／Telegram 使用者；服務在該分鐘未運行或時間已過**不補推**，每人每日最多一次（`/reset` 清除當日已推狀態例外，見下方）。
- **單一來回日期**：`date_start` 是出發日、`date_end` 是回程日，一次只查這一組日期，回傳該日期組合的多班航班；不再有旅遊天數（`trip_days`）與 14 天搜尋區間限制。未設定個人日期時預設「明天出發、回程＝出發 +7 天（含頭尾 8 天）」，隨本地當日動態重算；已設定的固定日期跨日後若出發日早於今天，會自動順延至明天起並維持原本含頭尾天數（寫回個人設定）；出發日必須是今天或之後，回程日不得早於出發日（同日允許）。
- 航空公司清單可依使用者個人增減，預設值為 `config.json` 的 `airlines`；`/airlines` 提供互動按鈕選單（切換預設航空、新增任意 2 碼航空代碼、重設），不可清空。航空公司代碼為 2 碼英數（IATA／英數代碼），機場為 3 碼 IATA；fast-flights 不提供名稱→代號查詢，因此不支援以航空公司或機場名稱設定。
- 轉機限制固定為最多 1 次（接受 0 次直飛與 1 次轉機，去程與回程皆同）。
- 查詢結果每筆為一班航班；總數最多 20 筆（依總價排序取最便宜）。LINE 每則 Flex carousel 最多 5 筆、Telegram 每則訊息最多 5 筆，超過拆成多則，最多 4 則共 20 筆。查價異常或無法解析的航班／日期靜默不顯示，不另加失敗警告；全部查詢失敗時 `/query` 回錯誤訊息、每日推播不送、API 回 `status=error`。
- 每位使用者可用各自聊天室的指令調整目的地、航空公司清單、出發／回程日期與每日推播（LINE 與 Telegram 皆用英文指令）；未設定欄位 fallback 到 config 或當日動態預設。個人設定存在 SQLite，重啟後保留；每日推播與個人查詢都套用自己的有效設定；`/query` 立即查詢不受推播開關影響。
- 每日推播依每位使用者的完整有效條件（目的地、出發日、回程日、航空公司清單）分組；相同組合共用一次搜尋、carousel 與當日快取，不同組合各自搜尋、各自計入每日額度。同日同條件第一次有結果後結果快取在記憶體，後續查詢不呼叫 provider、不扣次數。每日推播計入短時限流事件但不會被短時限流阻擋。
- fast-flights 重試延遲加入隨機 jitter（基準 × U(2/3, 4/3)），只降低固定節奏特徵，不保證避免驗證頁或限流。
- 多使用者：LINE／Telegram 都不再使用 allowlist；任何個人 1:1 聊天使用者加入或互動即可使用所有指令與設定。LINE follow、Telegram `/start` 或首次私人訊息會把使用者登記到 SQLite 名單；登記本身**不會**自動開啟每日推播，需另用 `/notify HH:MM` 開啟。LINE `unfollow` 會靜默移除推播登記（個人搜尋與 `/notify` 設定保留；重新 follow 且推播仍開啟者恢復到點推播）。舊的 allowlist env 只在首次啟動時一次性匯入登記表，之後不再影響權限或推播名單。
- 短時限流（`config.json` 的 `rate_limit`）：全體使用者與入口共用全域滑動視窗，只計實際呼叫 provider 的搜尋；聊天 `/query` 或 HTTP 超限時回覆「查詢次數過多，請稍後再試。」（HTTP 為 429 JSON），不呼叫 provider、不扣每日額度；快取命中不受限流影響。詳細設定與行為見下方「設定」與「HTTP 查詢」。

## LINE

### 訊息與查詢行為

- 查詢結果為 **1～4 則 Flex carousel**（每則最多 5 個 offer bubble，最多 20 筆），依總價由低到高排序後依序分包（例如 20 筆→5/5/5/5、12 筆→5/5/2、7 筆→5/2、≤5 筆→1 則）；每頁 bubble 含航線、航空公司、去程日期／時間、回程日期、來回總價（TWD）、來源、查詢時間與「查看 Google Flights」按鈕。價格為 Google Flights 來回總價（含稅／費），回程明細以 Google Flights 為準。輪播 altText 為「`TPE ⇄ FUK 低價機票提醒：N 筆，最低 NT$…`」。
- 每個 bot 訊息附 quick reply 七顆指令按鈕：指令說明（送出 `/help`）、立即查詢（`/query`）、日期（`/dates`）、目的地（`/destination`）、航空（`/airlines`）、推播（`/notify`）、重設（`/reset`）；按下即送出對應英文指令文字。`/dates` 互動提示另在「指令說明」之後（從左數第 2 顆）附 LINE 原生日期選擇器 action（共 8 items ≤ LINE 上限 13）。任何使用者加入好友或解除封鎖會收到歡迎訊息與指令清單。
- `/query`：同日同有效條件已有快取時直接 reply 回傳（即使已達短時限流也照常回覆）；需要實際查 Google Flights 時先 reply「查詢中，完成後會再傳送結果。」，完成後以 push 送結果（失敗／無結果／額度用盡／限流也以 push）。若 provider 未設定、無有效出發日，或預檢額度已用盡／短時限流已達上限且無快取，直接 reply 對應狀態訊息，不發 ACK。每日額度與短時限流同時成立時，優先回額度用盡訊息。
- 無符合條件時排程不推播、`/query` 回「今日無符合條件的推播內容。」；部分項目查價失敗或無法解析時靜默略過、不顯示警告，仍顯示其他成功結果；全部查詢失敗時排程不推播、`/query` 回「查詢暫時無法完成，請稍後再試。」；額度用盡且無快取時回「查價額度已用盡，請明天再試。」；短時限流且無快取時回「查詢次數過多，請稍後再試。」。
- 每日推播於每位開啟者自訂的本地 HH:MM 到點執行；同一分鐘到點且有效條件相同的使用者共用一次搜尋／結果訊息，不同條件各自搜尋；同日稍早同條件已有成功快取時直接重用、不呼叫 provider、不扣額度。某組失敗或額度用盡不影響其他組；個別使用者推播失敗不影響其他人，當天不重試失敗者；服務未在該分鐘運行、重啟或新開啟／改時間時當日時間已到或已過都**不補推**。
- LINE quick reply 官方僅支援 iOS／Android；桌面版不顯示整組 quick reply，仍可手動輸入英文指令與 `YYYY-MM-DD`。`/airlines` 選單使用 Flex 訊息內按鈕（桌機版也可按），選單按鈕以訊息指令送出（`/airlines toggle <代碼>`、`/airlines add`、`/airlines reset`）。

### 指令與個人設定

LINE 沒有原生 slash 指令選單，指令以文字訊息解析（支援前後空白）；每則 bot 訊息另附七顆指令 quick reply 按鈕，按鈕送出對應英文指令文字。任何個人 1:1 聊天使用者皆可使用所有指令與設定。

| 指令 | 行為 |
| --- | --- |
| `/query` | 立即查詢目前設定（流程見上）。 |
| `/destination` | 回覆目前有效目的地與出發地，開始互動輸入；下一則訊息回覆新目的地（3 碼 IATA，例如 `/destination FUK` 可同一則直接設定）。 |
| `/destination <3碼IATA>` | 直接設定自己的目的地（大小寫／空白正規化為大寫 3 碼，不得等於 config `origin`）。 |
| `/airlines` | 顯示目前航空公司清單與互動按鈕選單：按下各航空公司按鈕（`/airlines toggle <代碼>`）切換加入／移除；「新增代碼」（`/airlines add`）進入待填，下一則訊息輸入任意 2 碼英數代碼（重複不重複加入；非法清除待填）；「重設」（`/airlines reset`）恢復 config 預設清單。不可移除到空清單（至少保留 1 家）。 |
| `/dates` | 回覆目前有效出發日與回程日，附 LINE 原生日期選擇器；用日期選擇器或手動輸入 `YYYY-MM-DD` 完成「出發日 → 回程日」兩步設定；無 14 天區間限制。 |
| `/dates <出發日> <回程日>` | 直接設定單一來回日期（嚴格 `YYYY-MM-DD`；出發日今天起、回程日不得早於出發日；不套用 LINE 日期選擇器的平台範圍限制）。 |
| `/notify` | 查詢目前每日推播狀態（開啟／關閉與時間），不改設定、不進入待填。 |
| `/notify HH:MM` | 開啟並設定每日推播時間；嚴格 24 小時制兩位數 `HH:MM`（`00:00`～`23:59`）。若設定的時間早於或等於目前本地時間，當日不推、隔天該時間首次推播；若晚於目前時間且當日尚未推播，當日該時間推播。 |
| `/notify off` | 關閉每日推播並清除生效時間；重新開啟需再送 `/notify HH:MM`。 |
| `/reset` | 清除自己的目的地／日期／航空公司個人設定，同時關閉每日推播並清除時間（亦清除當日已推播狀態，同日可重新 `/notify` 未來時間再推一次）；回覆 config 預設與當日動態預設日期。 |
| `/help` | 回覆歡迎訊息與英文指令清單（含目前航線）。 |

- 不帶參數的 `/destination`、`/dates` 為互動式（顯示目前值＋輸入提示）；同訊息帶參數仍直接設定。`/airlines` 為互動按鈕選單。`/notify` 無參數只查狀態、不進入待填。所有設定以「與目前其他設定合併後的候選條件」完整驗證，失敗回錯誤且不改設定、不呼叫 provider、不消耗額度；`/notify` 非法時間／參數同樣回錯誤、不改設定、不查價、不扣額度。
- **待填規則**：每 `line:<userId>` 同時最多一筆，只存在記憶體、服務重啟清空；待填期間下一則一般文字視為輸入（目的地、`/dates` 出發／回程日期、`/airlines add` 的 2 碼代碼）。任何 slash 指令（`/query`、`/destination`、`/airlines`、`/dates`、`/notify`、`/reset`、`/help`、未知 slash）會先取消待填再照原本行為處理；驗證失敗清除待填；輸入成功或失敗後需重新送指令才能再設定（`/dates` 合法出發日只進入回程日階段）。
- **`/dates` 兩步流程**：出發日與回程日皆可用 LINE 原生日期選擇器（`datetimepicker`, `mode: date`）或手動 `YYYY-MM-DD`，可混用。LINE 互動出發日限 `1900-01-01`～`2100-12-30`（讓回程選擇器可帶 `min=出發日`、`max=2100-12-31` 並符合 LINE `max > min` 規則）；互動回程日手動輸入限 `1900-01-01`～`2100-12-31`；超出回「日期超出可選範圍。」、清待填、不改設定。同訊息 `/dates <出發日> <回程日>` 不受此互動平台範圍限制。出發日可為今天；出發日早於今天回「出發日不得早於今天。」；回程早於出發回「出發日不得晚於回程日。」。
- LINE 日期選擇器的 `postback` 事件經 webhook 處理：合法 postback（`source.type=user`、具 `userId`、非空 `postback.data`、可解析的 `params.date`、非空 `webhookEventId` 與 `replyToken`）會登記該使用者；有對應待填且階段／`data` 相符才處理，無對應待填（含重啟後按舊按鈕）或階段／`data` 不符則靜默忽略且不改待填。格式／日曆非法、缺漏欄位、缺 `webhookEventId` 或 `replyToken`、非 user 來源的 postback 都靜默忽略、不登記且不改待填；有效日期但違反規則（出發日早於今天、回程早於出發等）回既有錯誤文案並清除待填。
- 日期選擇器 action 位於 quick reply 從左數第 2 顆（在「指令說明」之後、其餘六顆指令按鈕之前）；LINE quick reply 官方僅支援 iOS／Android，桌面版不顯示整組 quick reply，仍可手動輸入英文指令與 `YYYY-MM-DD`。LINE Messaging API 目前沒有原生下拉選單（dropdown／select）訊息元件或 action（2026-12-19／21 查證官方文件），因此日期選擇維持原生日期選擇器＋手動輸入。
- 個人設定、航空公司 override、每日推播設定、每人每日已推播狀態、登記名單、短時搜尋事件存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），服務重啟後保留；新增 tables 不 bump schema version，保留既有 v3 資料。
- 舊的非 slash 文字指令（「立即查詢」「天數 N」「天數」「重設天數」）、舊中文 slash 指令（`/查詢`、`/目的地`、`/天數`、`/日期`、`/重設`）與 `/days` 皆已移除，收到時靜默不回覆、不改設定、不查價、不扣次（slash 仍會先取消待填）；未知 slash（含 `/start`）或其他文字同樣靜默，已知指令參數格式錯誤則回錯誤訊息。

### LINE 開放使用、登記與 `.env`

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
```

- 不再有 LINE user allowlist：任何個人 1:1 聊天來源（`source.type == "user"`）的使用者都能直接使用指令與設定；群組／多人聊天仍靜默忽略。
- 使用者登記：有效的文字訊息、follow、合法 postback 會把 `(line, userId)` 寫入 SQLite 登記名單（重複不重複、保留首次登記順序、重啟保留）；`follow` 即使缺 `replyToken`（不送歡迎、記 warning）仍會登記。LINE `unfollow` 會靜默移除該 userId 的推播登記（不推播、不回覆、清除記憶體待填、保留個人搜尋設定、航空公司 override 與 `/notify` 設定）；重新 follow 會重新登記並排在名單末端，若 `/notify` 仍開啟即恢復到點推播（仍不補推、每日最多一次）。
- 舊環境變數 `LINE_ALLOWED_USER_IDS`（空白時依序 fallback `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`）只在資料庫首次啟動時一次性匯入登記名單（與既有登記合併去重），並寫入已匯入旗標；之後修改／清空／移除 env、unfollow 清空或重啟都不會再匯入，也不再用於權限判斷。未設定任何舊 env 不影響開放使用。
- 所有使用者共用 `origin` 與 `config.airlines` 預設，但 `destination`／日期／航空公司清單／每日推播可用指令各自覆寫。每日推播對象為「`/notify` 已開啟且目前在登記名單內」的使用者；只登記未開啟或已 unfollow 者不推播；沒有符合者 `run_daily_search` 回 `no_due_users`、不搜尋。
- LINE push 訊息額度以收件人數計；`/query` 需要爬蟲時多送結果 push（ACK 是 reply；結果可能 1～4 則訊息物件同批送出），也會計入 push 額度。使用者變多時請注意 LINE push 額度。

## Telegram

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

## 設定（`config.json`）

```json
{
  "timezone": "Asia/Taipei",
  "origin": "TPE",
  "destination": "FUK",
  "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
  "daily_search_limit": 10,
  "rate_limit": {
    "max_queries": 10,
    "window_minutes": 60
  },
  "state_file": "data/travelbot.sqlite3"
}
```

- `origin`／`destination`：IATA 3 碼，需不同；`destination` 是未設定個人 override 的預設值。
- `airlines`：航空公司 2 碼英數預設 allowlist（非空、去重；loading 時保留 config 順序，查詢 criteria 會正規化排序）。使用者可用 `/airlines` 個人增減；個人清單是 allowlist，只顯示清單內可見航空公司；allowlist 是上限，不保證每條航線都有直飛或 1 次轉機。
- 日期：不再是 config 欄位；個人未設定時用當日動態預設（明天出發、+7 天回程），設定過固定日期跨日後若出發日早於今天則自動順延至明天起並維持原本天數。
- `daily_search_limit`：每日實際呼叫 Google Flights 上限（1～1000，未設定預設 10）；全體使用者和 HTTP API 共用，排程也計次。次數存 SQLite、重啟不重置、跨日歸零；claim 在呼叫 provider 前計次（provider 失敗仍計 1 次）。
- `rate_limit`：選填物件，含 `max_queries`（整數 1～1000，預設 10）與 `window_minutes`（整數 1～1440，預設 60）；省略或 `{}` 用預設，非物件／非整數／布林／`null`／超出範圍會啟動失敗。這是全體使用者與所有入口共用的全域**滑動視窗**上限：只計實際呼叫 provider 的搜尋（快取命中、未設定來源、無有效出發日、驗證失敗與被擋下的請求都不計）；provider 失敗或逾時在 claim 後仍計。事件時間戳存 SQLite、重啟不重置；恰在 `now - window_minutes` 的事件已過期。LINE／Telegram `/query` 與 HTTP 手動查詢在需要實際搜尋前檢查視窗，達上限即擋下並回覆稍後再試訊息；每日排程／手動推播的搜尋仍會計入事件但不被短時限流阻擋（只受 `daily_search_limit` 限制）。`daily_search_limit` 與短時限流同時觸發時，每日額度用盡優先。
- 每日推播時間不再是 config 欄位：`schedule`／`daily_at` 已移除（留著會啟動失敗），改由每位使用者用 `/notify HH:MM` 設定；預設全體關閉。`trip_days`、`date_start`／`date_end` 也不再由 config 設定（視為不支援 key，留著會啟動失敗）；其他已移除 key（`destinations_file`、`origin_airports`、`default_trip_days`、`exchange_rates_to_twd`、`search_window_days`、`monitors` 等）留著也會啟動失敗。

## HTTP 查詢

`GET /explore-flights-price` 回傳與 LINE／Telegram `/query` 同一管線的 JSON 結果（舊 `GET /query` 已移除）。參數皆選填，fallback：`destination` → config `destination`、`airlines` → config `airlines`、`date_start` → 當日動態預設出發日（明天）、`date_end` → 當日動態預設回程日（出發 +7 天）。API 不讀寫個人設定；相同有效條件與聊天查詢共用快取、短時限流與每日額度。

| 參數 | 說明 |
| --- | --- |
| `destination` | IATA 3 碼（trim 後轉大寫），不得等於 config `origin`。 |
| `airlines` | 選填，逗號分隔的 2 碼航空代碼（trim／轉大寫／去重）；覆寫 config 預設清單。空值或含非法代碼回 400 `field=airlines`。 |
| `date_start` | 出發日，嚴格 `YYYY-MM-DD`；今天起可查，早於今天回 400。 |
| `date_end` | 回程日，嚴格 `YYYY-MM-DD`；不得早於 `date_start`（同日允許）；無 14 天區間上限。 |

- 舊參數 `trip_days` 忽略（不報錯、不影響日期語意）；未知參數忽略；重複參數取最後一個。
- 參數先合併生效（含 fallback 預設日期）再驗證；只帶單邊 `date_start`／`date_end` 時另一邊用當日動態預設，合併結果不合法同樣回 400，因此自訂區間通常需同時帶 `date_start` 與 `date_end`。
- 驗證順序：`.env` 未設 `HTTP_QUERY_TOKEN` → 503；未帶或錯誤 `Authorization: Bearer` → 401；參數驗證失敗 → 400（`{"error":"invalid_query_parameters","message":"...","field":"..."}`，不呼叫 provider、不計額度、不送 LINE）；合法查詢先看當日快取，快取命中直接回 200；需要實際搜尋時若短時限流已達上限回 **HTTP 429** `{"error":"rate_limited","message":"查詢次數過多，請稍後再試。"}`（不呼叫 provider、不扣每日額度、不新增搜尋事件）；每日額度用盡維持 HTTP 200 `status=quota_exhausted`；其餘一律回 200，用 `status` 區分。
- 回應契約：成功／其他狀態的 `status` 為 `results`／`quota_exhausted`／`unconfigured`／`no_results`／`error`；非 `results` 附可讀 `message`（`error` 另附 `error_message`）。`results` 的 `offers` 最多 20 筆（依總價排序取最便宜），欄位含 `origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`departure_time`／`arrival_time`／`duration_minutes`／`total_price_twd`／`booking_url`／`source`／`queried_at`；`failed_dates` 為查價失敗的日期（ISO 字串），不在 `offers` 也不在 `failed_dates` 代表查價完成但無符合航班。查詢只讀結果，不送 LINE 訊息；同日同條件（含 airlines）快取直接回傳、不計額度也不受限流影響；HTTP 搜尋與聊天查詢共用同一個全域短時限流與每日額度。

```sh
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix&date_start=2027-02-08&date_end=2027-02-15&airlines=CI,BR"
# 經 ngrok 對外時另加 -H "ngrok-skip-browser-warning: 1"
```

### iPhone 捷徑（Shortcuts／Siri）

新增捷徑 →「取得 URL 內容」：URL 填 `https://<你的-ngrok-domain>/explore-flights-price`（可加 query 參數，如 `destination`、`date_start`、`date_end`、`airlines`），方法 `GET`，Headers 加 `Authorization: Bearer <HTTP_QUERY_TOKEN>` 與 `ngrok-skip-browser-warning: 1`；執行後用「取得字典值」取 `status`／`offers`（若回 HTTP 429 表示短時查詢次數過多，稍後再試）。一次查詢只查單一來回日期組合（一次 Google Flights 請求，最多回 20 筆），可能數十秒，捷徑過長可能逾時；同日相同條件的每日推播或個人查詢會暖快取。

## 本機啟動與測試

需要 Python 3.10 以上。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
cp config.example.json config.json
cp .env.example .env
.venv/bin/python -m travelbot
# 預設監聽 127.0.0.1:8080；健康檢查 http://127.0.0.1:8080/health
```

> 既有 `config.json` 若含已移除的 `schedule`／`daily_at`、`trip_days`、`date_start`／`date_end` 欄位需先移除，否則啟動失敗。

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

fast-flights 真實網路呼叫不在 unit test；需要時另跑 live smoke test（`scripts/live_behavior_check.py`）。

## 已知限制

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
