# 低價機票提醒 Bot（LINE + Telegram）

## 總覽

- 預設搜尋一條來回航線；出發地、預設目的地、預設旅遊天數與航空公司 allowlist 在 `config.json`，另提供 token 保護的 `GET /explore-flights-price` JSON 查詢。
- 每天 09:00（`timezone`，預設 Asia/Taipei）用 fast-flights 查 Google Flights 來回票價，把每個出發日最便宜的一筆依總價排序取前 8 天推播到 LINE。
- **動態搜索區間**：`start = 今天 + 1 個日曆月`（月末夾到該月最後一天），`end = start + 13 天`（含頭尾共 14 天）。只查去程與回程都落在區間內的來回票，`trip_days`（含出發日；6＝6 天 5 夜）必須 `2 <= trip_days <= 搜索天數`。早於今天的出發日會跳過；只找直飛（`max_stops=0`）。
- 每位 allowlist 使用者可用各自聊天室的指令調整目的地、旅遊天數、搜索日期區間（LINE 與 Telegram 皆用英文指令）；未設定欄位 fallback 到 config 或當日動態預設。個人設定存在 SQLite，重啟後保留；每日推播與個人查詢都套用自己的有效設定。
- 每日推播依每位使用者的完整有效條件分組；相同組合共用一次搜尋、carousel 與當日快取，不同組合各自搜尋、各自計入每日額度。同日同條件第一次有結果後結果快取在記憶體，後續查詢不呼叫 provider、不扣次數。
- fast-flights 相鄰日期查詢與重試延遲加入隨機 jitter（基準 × U(2/3, 4/3)），只降低固定節奏特徵，不保證避免驗證頁或限流。
- 多使用者：`.env` 的 `LINE_ALLOWED_USER_IDS` 設定允許的 LINE userId；名單外使用者完全靜默。未設定時依序 fallback 到 `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`。

## LINE

### 訊息與查詢行為

- 查詢結果為橫向 carousel（依總價排序，最多 8 天）；每頁含航線、航空公司、去程日期／時間、回程日期、來回總價（TWD）、來源、查詢時間與「查看 Google Flights」按鈕。價格為 Google Flights 來回總價（含稅／費），回程明細以 Google Flights 為準。
- 每個 bot 訊息附 quick reply 六顆指令按鈕：立即查詢（送出 `/query`）、目的地（`/destination`）、天數（`/days`）、日期（`/dates`）、重設（`/reset`）、指令說明（`/help`）；按下即送出對應英文指令文字。`/dates` 互動提示另在六顆按鈕後附 LINE 原生日期選擇器 action。allowlist 使用者加入好友或解除封鎖會收到歡迎訊息與指令清單。
- `/query`：同日同有效條件已有快取時直接 reply 回傳；需要實際查 Google Flights 時先 reply「查詢中，完成後會再傳送結果。」，完成後以 push 送結果（失敗／無結果／額度用盡也以 push）。若 provider 未設定、無有效出發日，或預檢額度已用盡且無快取，直接 reply 對應狀態訊息，不發 ACK。
- 無符合條件時排程不推播、`/query` 回「今日無符合條件的推播內容。」；部分日期查價失敗時 carousel 尾端加「⚠️ 部分日期查價失敗」，全部失敗時排程不推播、`/query` 回「查詢暫時無法完成，請稍後再試。」；額度用盡且無快取時回「查價額度已用盡，請明天再試。」。
- 每日推播依 allowlist 順序首次出現的有效條件分組；某組失敗或額度用盡不影響其他組；個別使用者推播失敗不影響其他人，當天不重試失敗者。

### 指令與個人設定

LINE 沒有原生 slash 指令選單，指令以文字訊息解析（支援前後空白）；每則 bot 訊息另附六顆指令 quick reply 按鈕，按鈕送出對應英文指令文字。所有指令僅 allowlist 使用者可用，名單外完全靜默。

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
- LINE 日期選擇器的 `postback` 事件經 webhook 處理：格式／日曆非法、缺漏 `params.date`、缺 `webhookEventId`、非 allowlist、無對應待填（含重啟後按舊按鈕）或階段不符的 postback 都靜默忽略且不改待填；有效日期但違反規則（結束早於開始、超過 14 天、`trip_days` 大於搜索天數）回既有錯誤文案並清除待填。
- 日期選擇器 action 位於 quick reply（接在六顆指令按鈕之後）；LINE quick reply 官方僅支援 iOS／Android，桌面版不顯示整組 quick reply，仍可手動輸入英文指令與 `YYYY-MM-DD`。
- 個人設定存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），服務重啟後保留。schema 版本提升時會 drop 可重建的儲存資料重來（不寫 migration）。
- 舊的非 slash 文字指令（「立即查詢」「天數 N」「天數」「重設天數」）與舊中文 slash 指令（`/查詢`、`/目的地`、`/天數`、`/日期`、`/重設`）已移除，收到時靜默不回覆、不改設定、不查價、不扣次（slash 仍會先取消待填）；未知 slash（含 `/start`）或其他文字同樣靜默，已知指令參數格式錯誤則回錯誤訊息。

### LINE allowlist 與 `.env`

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
LINE_ALLOWED_USER_IDS=Uxxxxxxxx,Uyyyyyyyy
```

- `LINE_ALLOWED_USER_IDS` 逗號分隔；空白忽略、重複去重、順序保留；未設定或空白時 fallback 到 `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`。名單為空時 fail closed（服務可啟動但不回覆、不推播、不 claim 排程）。
- 名單內所有人共用 `origin` 與 `airlines`，但 `destination`／`trip_days`／日期區間可用指令各自覆寫。新名單要包含原本的推播使用者；若舊 `LINE_USER_ID` 與 `LINE_ALLOWED_USER_ID` 不同，必要時兩者都放入。
- LINE push 訊息額度以收件人數計；`/query` 需要爬蟲時多送一則結果 push（ACK 是 reply），也會計入 push 額度。

## Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）；與 LINE 共用查價管線、當日快取與每日額度，每日推播同時送到兩個管道名單。

```sh
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
TELEGRAM_ALLOWED_CHAT_IDS=123456789,987654321
```

- `TELEGRAM_BOT_TOKEN` 空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）；`TELEGRAM_ALLOWED_CHAT_IDS` 逗號分隔，名單外 chat 完全靜默（與 LINE 一致）。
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
  - `/dates`：先以 Reply keyboard 顯示今天 +1 個月起 14 天的開始日按鈕，選定或手動輸入後再顯示開始日起 14 天的結束日按鈕；結束日驗證成功才寫入，成功／失敗皆清待填並移除鍵盤（入口提示前已選日期期間的 slash 取消不額外移除鍵盤，為已知限制）。
  - 待填規則與 LINE 相同（每 chat 一筆、記憶體、slash 取消、失敗清除）；項目按鈕與 Telegram ForceReply 皆為 Telegram 專用，不會出現在 LINE。
  - Telegram 用戶端不支援由 bot 把指令自動填入原本訊息輸入框；點選選單指令或訊息內的 `/query` 等指令文字仍會立即送出（平台行為）。
- 呈現：查詢結果為精簡摘要（出發日、航空公司、來回總價），明細（航線、去程時間／時長、回程日）收在 `parse_mode="HTML"` 的 `<blockquote expandable>` 預設收合；正文不顯示 booking URL，前 8 筆附「查看 YYYY-MM-DD 航班」inline URL 按鈕（每列最多 2 顆）。狀態訊息一般為純文字；Telegram 沒有 LINE quick reply 或 inline callback 指令按鈕。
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
  "state_file": "data/travelbot.sqlite3"
}
```

- `origin`／`destination`：IATA 3 碼，需不同；`destination`、`trip_days`（`2..14`，含出發日總天數）是未設定個人 override 的預設值。
- `airlines`：航空公司 2 碼 allowlist，只顯示清單內可見航空公司；allowlist 是上限，不保證每條航線都有直飛。
- `daily_search_limit`：每日實際呼叫 Google Flights 上限（1～1000，未設定預設 10）；全體使用者和 HTTP API 共用，排程也計次。次數存 SQLite、重啟不重置、跨日歸零；claim 在呼叫 provider 前計次（provider 失敗仍計 1 次）。
- `date_start`／`date_end` 不再由 config 設定（視為不支援 key，留著會啟動失敗）；其他已移除 key（`destinations_file`、`origin_airports`、`default_trip_days`、`exchange_rates_to_twd`、`search_window_days`、`monitors` 等）留著也會啟動失敗。

## HTTP 查詢

`GET /explore-flights-price` 回傳與 LINE `/query` 同一管線的 JSON 結果（舊 `GET /query` 已移除）。參數皆選填，fallback：`destination` → config `destination`、`trip_days` → config `trip_days`、`date_start`／`date_end` → 當日動態預設日期。API 不讀寫 LINE 個人設定；相同有效條件與 LINE 共用快取與額度。

| 參數 | 說明 |
| --- | --- |
| `destination` | IATA 3 碼（trim 後轉大寫），不得等於 config `origin`。 |
| `trip_days` | ASCII 整數字串，`2 <= trip_days <= 搜索天數`（實質上限 14）。 |
| `date_start` | 嚴格 `YYYY-MM-DD`；與 `date_end` 含頭尾不得超過 14 天。 |
| `date_end` | 嚴格 `YYYY-MM-DD`；開始不得晚於結束。 |

- 參數先與 fallback 合併再驗證；只帶單邊日期時另一邊用當日動態預設，合併結果不合法同樣回 400，因此自訂區間通常需同時帶 `date_start` 與 `date_end`。重複參數取最後一個，未知參數忽略。
- 驗證順序：`.env` 未設 `HTTP_QUERY_TOKEN` → 503；未帶或錯誤 `Authorization: Bearer` → 401；參數驗證失敗 → 400（`{"error":"invalid_query_parameters","message":"...","field":"..."}`，不呼叫 provider、不計額度、不送 LINE）；合法進入搜尋後一律回 200，用 `status` 區分。
- 回應契約：`status` 為 `results`／`quota_exhausted`／`unconfigured`／`no_results`／`error`；非 `results` 附可讀 `message`（`error` 另附 `error_message`）。`results` 的 `offers` 為每個出發日最便宜一筆（不套用 LINE 前 8 天上限，依總價排序），欄位含 `origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`departure_time`／`arrival_time`／`duration_minutes`／`total_price_twd`／`booking_url`／`source`／`queried_at`；`failed_dates` 為查價失敗的出發日，不在 `offers` 也不在 `failed_dates` 代表查價完成但無符合航班。查詢只讀結果，不送 LINE 訊息；同日同條件快取直接回傳、不計額度。

```sh
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix&trip_days=6&date_start=2027-02-08&date_end=2027-02-21"
# 經 ngrok 對外時另加 -H "ngrok-skip-browser-warning: 1"
```

### iPhone 捷徑（Shortcuts／Siri）

新增捷徑 →「取得 URL 內容」：URL 填 `https://<你的-ngrok-domain>/explore-flights-price`（可加 query 參數），方法 `GET`，Headers 加 `Authorization: Bearer <HTTP_QUERY_TOKEN>` 與 `ngrok-skip-browser-warning: 1`；執行後用「取得字典值」取 `status`／`offers`。冷查詢（當天尚無快取，09:00 排程前或重啟後第一次）依 `trip_days` 最多查 13 個出發日，可能數十秒，捷徑過長可能逾時；09:00 排程與啟動 catch-up 會暖快取。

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
- 預設日期區間隨當日變動（同時區內固定，跨日重算）；個人 `/dates` 設定的固定日期不重算，`/reset` 回動態預設。時區以 config `timezone` 為準。
- Google Flights 可能以驗證頁限流，屬外部風險，jitter 不保證避免。
- 多使用者每日推播按收件人數消耗 LINE push 額度；同日不同有效條件各自搜尋會增加 Google Flights 請求數、排程時間與每日共用額度（無 per-group 保留，分組依 allowlist 順序）。
- 個人設定存 SQLite；schema 版本提升會 drop 可重建資料（不寫 migration）。
- 舊 HTTP `GET /query` 與舊中文文字指令已移除；iPhone 捷徑／client 需改用 `/explore-flights-price`；LINE 與 Telegram 的舊中文 slash 皆不再有效。
- 中斷後的排程補送與 reply／push fallback 皆為 at-least-once，可能重複一次。
- LINE quick reply 主要支援 iOS／Android；桌面版可能不顯示整組 quick reply（含六顆指令按鈕與 `/dates` 的日期選擇器按鈕），仍可手動輸入英文指令與 `YYYY-MM-DD`。
- 互動設定待填狀態只存記憶體、重啟清空；slash 取消 `/dates` 待填時不額外移除舊鍵盤（完成／驗證失敗會移除；LINE 日期快選為 quick reply，平台隨新訊息收起）。
- `GET /explore-flights-price` 經 ngrok 對外公開，僅單一靜態 token 保護（無 per-client 金鑰或嘗試次數鎖定）；token 外洩時更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟。
