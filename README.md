# 低價機票提醒 Bot（LINE + Telegram）

## 總覽

- 預設搜尋一條來回航線；出發地、預設目的地、預設旅遊天數與航空公司 allowlist 在 `config.json`，另提供 token 保護的 `GET /explore-flights-price` JSON 查詢。
- 每天 09:00（`timezone`，預設 Asia/Taipei）用 fast-flights 查 Google Flights 來回票價，把每個出發日最便宜的一筆依總價排序取前 8 天推播到 LINE。
- **動態搜索區間**：`start = 明天`（今天 + 1 天），`end = start + 13 天`（含頭尾共 14 天；即明天～明天+13 天）。只查去程與回程都落在區間內的來回票，`trip_days`（含出發日；6＝6 天 5 夜）必須 `2 <= trip_days <= 搜索天數`。早於今天的出發日會跳過；只找直飛（`max_stops=0`）。
- 每位使用者可用各自聊天室的指令調整目的地、旅遊天數、搜索日期區間（LINE 與 Telegram 皆用英文指令）；未設定欄位 fallback 到 config 或當日動態預設。個人設定存在 SQLite，重啟後保留；每日推播與個人查詢都套用自己的有效設定。
- 每日推播依每位使用者的完整有效條件分組；相同組合共用一次搜尋、carousel 與當日快取，不同組合各自搜尋、各自計入每日額度。同日同條件第一次有結果後結果快取在記憶體，後續查詢不呼叫 provider、不扣次數。每日推播計入短時限流事件但不會被短時限流阻擋。
- fast-flights 相鄰日期查詢與重試延遲加入隨機 jitter（基準 × U(2/3, 4/3)），只降低固定節奏特徵，不保證避免驗證頁或限流。
- 多使用者：LINE／Telegram 都不再使用 allowlist；任何個人 1:1 聊天使用者加入或互動即可使用所有指令與設定。LINE follow、Telegram `/start` 或首次私人訊息會把使用者登記到 SQLite 名單，每日推播送給所有已登記使用者；LINE `unfollow` 會靜默移除登記（個人設定保留）。舊的 allowlist env 只在首次啟動時一次性匯入登記表，之後不再影響權限或推播名單。
- 短時限流（`config.json` 的 `rate_limit`）：全體使用者與入口共用全域滑動視窗，只計實際呼叫 provider 的搜尋；聊天 `/query` 或 HTTP 超限時回覆「查詢次數過多，請稍後再試。」（HTTP 為 429 JSON），不呼叫 provider、不扣每日額度；快取命中不受限流影響。詳細設定與行為見下方「設定」與「HTTP 查詢」。

## LINE

### 訊息與查詢行為

- 查詢結果為橫向 carousel（依總價排序，最多 8 天）；每頁含航線、航空公司、去程日期／時間、回程日期、來回總價（TWD）、來源、查詢時間與「查看 Google Flights」按鈕。價格為 Google Flights 來回總價（含稅／費），回程明細以 Google Flights 為準。
- 每個 bot 訊息附 quick reply 六顆指令按鈕：立即查詢（送出 `/query`）、目的地（`/destination`）、天數（`/days`）、日期（`/dates`）、重設（`/reset`）、指令說明（`/help`）；按下即送出對應英文指令文字。`/dates` 互動提示另在六顆按鈕後附 LINE 原生日期選擇器 action。任何使用者加入好友或解除封鎖會收到歡迎訊息與指令清單。
- `/query`：同日同有效條件已有快取時直接 reply 回傳（即使已達短時限流也照常回覆）；需要實際查 Google Flights 時先 reply「查詢中，完成後會再傳送結果。」，完成後以 push 送結果（失敗／無結果／額度用盡／限流也以 push）。若 provider 未設定、無有效出發日，或預檢額度已用盡／短時限流已達上限且無快取，直接 reply 對應狀態訊息，不發 ACK。每日額度與短時限流同時成立時，優先回額度用盡訊息。
- 無符合條件時排程不推播、`/query` 回「今日無符合條件的推播內容。」；部分日期查價失敗時 carousel 尾端加「⚠️ 部分日期查價失敗」，全部失敗時排程不推播、`/query` 回「查詢暫時無法完成，請稍後再試。」；額度用盡且無快取時回「查價額度已用盡，請明天再試。」；短時限流且無快取時回「查詢次數過多，請稍後再試。」。
- 每日推播依登記順序首次出現的有效條件分組（條件組依該組首位登記順序；同組內先依頻道分組、各頻道內依登記順序推送）；某組失敗或額度用盡不影響其他組；個別使用者推播失敗不影響其他人，當天不重試失敗者。

### 指令與個人設定

LINE 沒有原生 slash 指令選單，指令以文字訊息解析（支援前後空白）；每則 bot 訊息另附六顆指令 quick reply 按鈕，按鈕送出對應英文指令文字。任何個人 1:1 聊天使用者皆可使用所有指令與設定。

| 指令 | 行為 |
| --- | --- |
| `/query` | 立即查詢目前設定（流程見上）。 |
| `/destination` | 回覆目前有效目的地與出發地，開始互動輸入；下一則訊息回覆新目的地（3 碼 IATA，例如 `/destination FUK` 可同一則直接設定）。 |
| `/destination <3碼IATA>` | 直接設定自己的目的地（大小寫／空白正規化為大寫 3 碼，不得等於 config `origin`）。 |
| `/days` | 回覆目前有效旅遊天數與可輸入整數範圍（`2～目前搜索天數`），開始互動輸入；下一則訊息回覆新天數。 |
| `/days <N>` | 直接設定旅遊天數（`2 <= N <= 目前有效搜索天數`，最大 14；ASCII 數字）。 |
| `/dates` | 回覆目前有效搜索日期區間與開始日格式，附 LINE 原生日期選擇器；用手機版日期選擇器或手動輸入 `YYYY-MM-DD` 完成「開始日 → 結束日」兩步設定。 |
| `/dates <開始> <結束>` | 直接設定搜索日期區間（嚴格 `YYYY-MM-DD`；含頭尾最多 14 天、開始不得晚於結束、`trip_days <= 區間天數`）。 |
| `/reset` | 清除自己的目的地／天數／日期個人設定，回覆 config 預設與當日動態預設日期。 |
| `/help` | 回覆歡迎訊息與英文指令清單（含目前航線）。 |

- 不帶參數的 `/destination`、`/days`、`/dates` 改為互動式（顯示目前值＋輸入提示），不再只顯示目前值；同訊息帶參數仍直接設定。所有設定以「與目前其他設定合併後的候選條件」完整驗證，失敗回錯誤且不改設定、不呼叫 provider、不消耗額度。
- **待填規則**：每 `line:<userId>` 同時最多一筆，只存在記憶體、服務重啟清空；待填期間下一則一般文字視為輸入。任何 slash 指令（`/query`、`/destination`、`/days`、`/dates`、`/reset`、`/help`、未知 slash）會先取消待填再照原本行為處理；驗證失敗清除待填；輸入成功或失敗後需重新送指令才能再設定（`/dates` 合法開始日只進入結束日階段）。
- **`/dates` 兩步流程**：開始日與結束日皆可用 LINE 原生日期選擇器（`datetimepicker`, `mode: date`）或手動 `YYYY-MM-DD`，可混用。互動開始日限 `1900-01-01`～`2100-12-18`（讓結束日選擇器 `min=開始日`、`max=開始日+13 天` 留在 LINE 日期選擇器 `1900-01-01`～`2100-12-31` 範圍內），超出回「日期超出可選範圍。」、清待填、不改設定；同訊息 `/dates <開始> <結束>` 不受此互動範圍限制。
- LINE 日期選擇器的 `postback` 事件經 webhook 處理：合法 postback（`source.type=user`、具 `userId`、非空 `postback.data`、可解析的 `params.date`、非空 `webhookEventId` 與 `replyToken`）會登記該使用者；有對應待填且階段／`data` 相符才處理，無對應待填（含重啟後按舊按鈕）或階段／`data` 不符則靜默忽略且不改待填。格式／日曆非法、缺漏欄位、缺 `webhookEventId` 或 `replyToken`、非 user 來源的 postback 都靜默忽略、不登記且不改待填；有效日期但違反規則（結束早於開始、超過 14 天、`trip_days` 大於搜索天數）回既有錯誤文案並清除待填。
- 日期選擇器 action 位於 quick reply（接在六顆指令按鈕之後）；LINE quick reply 官方僅支援 iOS／Android，桌面版不顯示整組 quick reply，仍可手動輸入英文指令與 `YYYY-MM-DD`。LINE Messaging API 目前沒有原生下拉選單（dropdown／select）訊息元件或 action（2026-12-19 查證官方文件），因此日期選擇維持原生日期選擇器＋手動輸入。
- 個人設定、登記名單、短時搜尋事件存在 SQLite（個人設定 key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），服務重啟後保留；新增 tables 不 bump schema version，保留既有 v3 資料。
- 舊的非 slash 文字指令（「立即查詢」「天數 N」「天數」「重設天數」）與舊中文 slash 指令（`/查詢`、`/目的地`、`/天數`、`/日期`、`/重設`）已移除，收到時靜默不回覆、不改設定、不查價、不扣次（slash 仍會先取消待填）；未知 slash（含 `/start`）或其他文字同樣靜默，已知指令參數格式錯誤則回錯誤訊息。

### LINE 開放使用、登記與 `.env`

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
```

- 不再有 LINE user allowlist：任何個人 1:1 聊天來源（`source.type == "user"`）的使用者都能直接使用指令與設定；群組／多人聊天仍靜默忽略。
- 使用者登記：有效的文字訊息、follow、合法 postback 會把 `(line, userId)` 寫入 SQLite 登記名單（重複不重複、保留首次登記順序、重啟保留）；`follow` 即使缺 `replyToken`（不送歡迎、記 warning）仍會登記。LINE `unfollow` 會靜默移除該 userId 的推播登記（不回覆、清除記憶體待填、保留個人搜尋設定）；重新 follow 會重新登記並排在名單末端。
- 舊環境變數 `LINE_ALLOWED_USER_IDS`（空白時依序 fallback `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`）只在資料庫首次啟動時一次性匯入登記名單（與既有登記合併去重），並寫入已匯入旗標；之後修改／清空／移除 env、unfollow 清空或重啟都不會再匯入，也不再用於權限判斷。未設定任何舊 env 不影響開放使用。
- 所有使用者共用 `origin` 與 `airlines`，但 `destination`／`trip_days`／日期區間可用指令各自覆寫。每日推播對象為所有已登記使用者；沒有任何登記時 `run_daily_search` 回 `no_recipients`、不 claim 排程、不搜尋。
- LINE push 訊息額度以收件人數計；`/query` 需要爬蟲時多送一則結果 push（ACK 是 reply），也會計入 push 額度。使用者變多時請注意 LINE push 額度。

## Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）；與 LINE 共用查價管線、當日快取、短時限流與每日額度，每日推播同時送到兩個管道已登記使用者。

```sh
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
```

- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）。
- 不再有 Telegram allowlist：只接受私人聊天（`chat.type == "private"`）的任何 chat id；群組／supergroup／頻道／缺少 chat.type 的 update 靜默忽略。`/start` 或首次私人訊息會登記 `(telegram, chat id)` 供每日推播，重複不重複、重啟保留。
- 舊 `TELEGRAM_ALLOWED_CHAT_IDS` 只在資料庫首次啟動時一次性匯入登記名單，之後不再用於權限或推播名單。Telegram 沒有 unfollow 事件；封鎖 bot 不會自動移除登記，推播失敗只記 log、不影響其他人。
- Telegram 使用英文 slash 指令，個人設定與 LINE 獨立（`telegram:<chat id>`），語意與 LINE 對應指令相同：
  - `/query`：立即查詢目前設定
  - `/destination [3碼IATA]`：查看或設定目的地
  - `/days [N]`：查看或設定旅遊天數
  - `/dates [開始] [結束]`：查看或設定搜索日期區間
  - `/reset`：清除個人設定，回復預設
  - `/start`：歡迎訊息與指令清單
- 啟動 polling 時自動呼叫 `setMyCommands` 註冊 6 個英文指令與繁中描述的選單（輸入 `/` 或按選單可點選），失敗只記 warning、不影響 polling；群組指令 `@botname` 後綴自動剝除；舊中文 slash 與未知指令（含 `/help`）靜默。
- 不帶參數的設定指令為互動式（同訊息帶參數如 `/destination FUK`、`/days 6`、`/dates 2027-02-08 2027-02-21` 仍直接設定）：
  - `/destination`、`/days`：回覆目前有效值與輸入格式（`/days` 顯示目前搜索天數允許的整數範圍）並附 `ForceReply`；下一則訊息視為輸入，成功更新、失敗回錯誤並清除待填。
  - `/dates`：先以 Reply keyboard 顯示明天起 14 天的開始日按鈕，選定或手動輸入後再顯示開始日起 14 天的結束日按鈕；結束日驗證成功才寫入，成功／失敗皆清待填並移除鍵盤（入口提示前已選日期期間的 slash 取消不額外移除鍵盤，為已知限制）。Telegram Bot API 的 `reply_markup` 沒有原生下拉選單或日期選擇器；Widgets 只支援按鈕（`select`／`input` 被移除）、Rich Messages 也沒有 `select`（2026-12-19 查證 Bot API 10.5 官方文件：`sendMessage`、`KeyboardButton`／`InlineKeyboardButton`、Rich Messages 見 https://core.telegram.org/bots/api ，Widgets 見 https://core.telegram.org/bots/widgets ），因此日期選擇維持日期按鈕鍵盤＋手動輸入。
  - 待填規則與 LINE 相同（每 chat 一筆、記憶體、slash 取消、失敗清除）；項目按鈕與 Telegram ForceReply 皆為 Telegram 專用，不會出現在 LINE。
  - Telegram 用戶端不支援由 bot 把指令自動填入原本訊息輸入框；點選選單指令或訊息內的 `/query` 等指令文字仍會立即送出（平台行為）。
- 呈現：查詢結果與每日推播的每筆結果為精簡摘要（出發日、航空公司、來回總價），摘要行本身為訊息內可點連結（`parse_mode="HTML"` 的 `<a href="…">`，連到該筆 booking URL），明細（航線、去程時間／時長、回程日）收在 `<blockquote expandable>` 預設收合；不另外顯示原始 URL，也不附 inline URL 按鈕（前 8 筆皆比照）。狀態訊息一般為純文字；Telegram 沒有 LINE quick reply 或 inline callback 指令按鈕。
- 每日額度全域共用；Telegram 去重使用 `getUpdates` 的 `update_id` offset（啟動時從 SQLite 還原），回應遺失或極窄窗 crash 仍可能重複一次，與 LINE at-least-once 限制相同。

## 設定（`config.json`）

```json
{
  "timezone": "Asia/Taipei",
  "schedule": { "daily_at": "09:00" },
  "origin": "TPE",
  "destination": "FUK",
  "trip_days": 6,
  "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
  "daily_search_limit": 10,
  "rate_limit": {
    "max_queries": 10,
    "window_minutes": 60
  },
  "state_file": "data/travelbot.sqlite3"
}
```

- `origin`／`destination`：IATA 3 碼，需不同；`destination`、`trip_days`（`2..14`，含出發日總天數）是未設定個人 override 的預設值。
- `airlines`：航空公司 2 碼 allowlist，只顯示清單內可見航空公司；allowlist 是上限，不保證每條航線都有直飛。
- `daily_search_limit`：每日實際呼叫 Google Flights 上限（1～1000，未設定預設 10）；全體使用者和 HTTP API 共用，排程也計次。次數存 SQLite、重啟不重置、跨日歸零；claim 在呼叫 provider 前計次（provider 失敗仍計 1 次）。
- `rate_limit`：選填物件，含 `max_queries`（整數 1～1000，預設 10）與 `window_minutes`（整數 1～1440，預設 60）；省略或 `{}` 用預設，非物件／非整數／布林／`null`／超出範圍會啟動失敗。這是全體使用者與所有入口共用的全域**滑動視窗**上限：只計實際呼叫 provider 的搜尋（快取命中、未設定來源、無有效出發日、驗證失敗與被擋下的請求都不計）；provider 失敗或逾時在 claim 後仍計。事件時間戳存 SQLite、重啟不重置；恰在 `now - window_minutes` 的事件已過期。LINE／Telegram `/query` 與 HTTP 手動查詢在需要實際搜尋前檢查視窗，達上限即擋下並回覆稍後再試訊息；每日排程／手動推播的搜尋仍會計入事件但不被短時限流阻擋（只受 `daily_search_limit` 限制）。`daily_search_limit` 與短時限流同時觸發時，每日額度用盡優先。
- `date_start`／`date_end` 不再由 config 設定（視為不支援 key，留著會啟動失敗）；其他已移除 key（`destinations_file`、`origin_airports`、`default_trip_days`、`exchange_rates_to_twd`、`search_window_days`、`monitors` 等）留著也會啟動失敗。

## HTTP 查詢

`GET /explore-flights-price` 回傳與 LINE `/query` 同一管線的 JSON 結果（舊 `GET /query` 已移除）。參數皆選填，fallback：`destination` → config `destination`、`trip_days` → config `trip_days`、`date_start`／`date_end` → 當日動態預設日期。API 不讀寫 LINE 個人設定；相同有效條件與 LINE 共用快取、短時限流與每日額度。

| 參數 | 說明 |
| --- | --- |
| `destination` | IATA 3 碼（trim 後轉大寫），不得等於 config `origin`。 |
| `trip_days` | ASCII 整數字串，`2 <= trip_days <= 搜索天數`（實質上限 14）。 |
| `date_start` | 嚴格 `YYYY-MM-DD`；與 `date_end` 含頭尾不得超過 14 天。 |
| `date_end` | 嚴格 `YYYY-MM-DD`；開始不得晚於結束。 |

- 參數先與 fallback 合併再驗證；只帶單邊日期時另一邊用當日動態預設，合併結果不合法同樣回 400，因此自訂區間通常需同時帶 `date_start` 與 `date_end`。重複參數取最後一個，未知參數忽略。
- 驗證順序：`.env` 未設 `HTTP_QUERY_TOKEN` → 503；未帶或錯誤 `Authorization: Bearer` → 401；參數驗證失敗 → 400（`{"error":"invalid_query_parameters","message":"...","field":"..."}`，不呼叫 provider、不計額度、不送 LINE）；合法查詢先看當日快取，快取命中直接回 200；需要實際搜尋時若短時限流已達上限回 **HTTP 429** `{"error":"rate_limited","message":"查詢次數過多，請稍後再試。"}`（不呼叫 provider、不扣每日額度、不新增搜尋事件）；每日額度用盡維持 HTTP 200 `status=quota_exhausted`；其餘一律回 200，用 `status` 區分。
- 回應契約：成功／其他狀態的 `status` 為 `results`／`quota_exhausted`／`unconfigured`／`no_results`／`error`；非 `results` 附可讀 `message`（`error` 另附 `error_message`）。`results` 的 `offers` 為每個出發日最便宜一筆（不套用 LINE 前 8 天上限，依總價排序），欄位含 `origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`departure_time`／`arrival_time`／`duration_minutes`／`total_price_twd`／`booking_url`／`source`／`queried_at`；`failed_dates` 為查價失敗的出發日，不在 `offers` 也不在 `failed_dates` 代表查價完成但無符合航班。查詢只讀結果，不送 LINE 訊息；同日同條件快取直接回傳、不計額度也不受限流影響；HTTP 搜尋與聊天查詢共用同一個全域短時限流與每日額度。

```sh
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix&trip_days=6&date_start=2027-02-08&date_end=2027-02-21"
# 經 ngrok 對外時另加 -H "ngrok-skip-browser-warning: 1"
```

### iPhone 捷徑（Shortcuts／Siri）

新增捷徑 →「取得 URL 內容」：URL 填 `https://<你的-ngrok-domain>/explore-flights-price`（可加 query 參數），方法 `GET`，Headers 加 `Authorization: Bearer <HTTP_QUERY_TOKEN>` 與 `ngrok-skip-browser-warning: 1`；執行後用「取得字典值」取 `status`／`offers`（若回 HTTP 429 表示短時查詢次數過多，稍後再試）。冷查詢（當天尚無快取，09:00 排程前或重啟後第一次）依 `trip_days` 最多查 13 個出發日，可能數十秒，捷徑過長可能逾時；09:00 排程與啟動 catch-up 會暖快取。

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

> 既有 `config.json` 若含舊 `date_start`／`date_end`（或確認 `trip_days` 為 2～14）需先修正，否則啟動失敗。

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

fast-flights 真實網路呼叫不在 unit test；需要時另跑 live smoke test（`scripts/live_behavior_check.py`）。

## 已知限制

- 當日快取與查詢鎖只在單一 service process 記憶體；重啟後當天可能重新查詢；請維持單一 uvicorn process、不要多 worker。只有成功結果進快取（`error`／`no_results` 不快取）。
- 預設日期區間為明天～明天+13 天（含頭尾 14 天），隨當日變動（同時區內固定，跨日重算）；個人 `/dates` 設定的固定日期不重算，`/reset` 回動態預設。時區以 config `timezone` 為準。
- Google Flights 可能以驗證頁限流，屬外部風險，jitter 不保證避免。
- 多使用者每日推播按收件人數消耗 LINE push 額度；同日不同有效條件各自搜尋會增加 Google Flights 請求數、排程時間與每日共用額度（無 per-group 保留，分組依登記順序、組內依頻道與登記順序）。
- 短時限流為全域合計且只存事件時間在 SQLite；無法按使用者區分，超限時所有人都會被暫時擋下至視窗滑出；每日排程推播不受阻擋但仍會消耗視窗額度（可能延長手動查詢被限流的時間）。
- 個人設定、登記名單、搜尋事件存 SQLite；新增 tables 不 bump schema version（保留既有 v3 資料與設定），未來若版本提升會 drop 可重建資料（不寫 migration）。
- 舊 HTTP `GET /query` 與舊中文文字指令已移除；iPhone 捷徑／client 需改用 `/explore-flights-price`；LINE 與 Telegram 的舊中文 slash 皆不再有效。
- 中斷後的排程補送與 reply／push fallback 皆為 at-least-once，可能重複一次。
- LINE quick reply 主要支援 iOS／Android；桌面版可能不顯示整組 quick reply（含六顆指令按鈕與 `/dates` 的日期選擇器按鈕），仍可手動輸入英文指令與 `YYYY-MM-DD`。
- 互動設定待填狀態只存記憶體、重啟清空；slash 取消 `/dates` 待填時不額外移除舊鍵盤（完成／驗證失敗會移除；LINE 日期快選為 quick reply，平台隨新訊息收起）。
- `GET /explore-flights-price` 經 ngrok 對外公開，僅單一靜態 token 保護（無 per-client 金鑰或嘗試次數鎖定）；token 外洩時更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟。
