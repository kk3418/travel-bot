# 低價機票提醒 Bot（LINE + Telegram）

## 這個 bot 在做什麼

- 預設搜尋 **一條來回航線**；出發地（`origin`）、預設目的地（`destination`）、預設來回天數（`trip_days`）與航空公司 allowlist 放在 `config.json`。指定航空公司 allowlist 仍由 config 統一管理。
- 每天 09:00（`config.json` 的 `timezone`，預設 Asia/Taipei）用 fast-flights 查 Google Flights 來回票價，把每個出發日最便宜的一筆依總價排序取前 8 天推播到 LINE。
- **搜索日期區間不再寫在 config**：預設區間依執行當日動態計算，`start = 今天 + 1 個日曆月`（月末溢位夾到該月最後一天，例如 1/31 → 2/28 或 2/29），`end = start + 13 天`（含頭尾共 **14 天**）。此區間是**完整旅遊區間**：只查去程與回程都落在區間內的來回票，且 `trip_days`（含出發日總天數，`trip_days=6` 表示 6 天 5 夜）必須 `2 <= trip_days <= 搜索天數`。
  - 例：區間 `2027-02-08`～`2027-02-21`（14 天）、`trip_days=6` → 出發日只取 `2027-02-08`～`2027-02-16`（9 天），回程為 `2027-02-13`～`2027-02-21`；`date_end` 不再本身作為出發日。
- 只找直飛（`max_stops=0`）；早於今天的出發日會自動跳過；搜索日期區間含頭尾最多 14 天，`trip_days` 上限實質為 14，`config.json` 的 `trip_days` 也必須是 2～14，否則啟動失敗。
- 每位 allowlist 使用者可各自用聊天室 slash 指令調整**目的地、旅遊天數、搜索日期區間**（LINE 使用中文指令、Telegram 使用英文指令），未設定的欄位 fallback 到 `config.json` 的 `destination`／`trip_days` 或當日動態預設日期。個人設定存在 SQLite，服務重啟後保留；每日推播與個人 `/查詢`（Telegram `/query`）都套用自己的有效設定。
- 每日推播依每位使用者的**完整有效條件**（`origin`、`destination`、`date_start`、`date_end`、`trip_days`）分組：相同組合共用一次 Google Flights 搜尋、同一份 carousel 與當日快取；不同組合各自搜尋、各自計入每日額度。每個相異組合實際呼叫 provider 的搜尋計 1 次 `daily_search_limit`，快取命中不計。
- 同一天、相同有效條件第一次有結果後，結果會快取在記憶體；後續同條件查詢回傳完全相同的 carousel，不再呼叫 Google Flights，也不消耗查詢次數。不同條件各自快取、互不命中。服務重啟後快取消失，同一天可能重新查詢。
- 多使用者：`.env` 的 `LINE_ALLOWED_USER_IDS` 設定允許的 LINE userId；名單外使用者完全靜默。未設定新變數時會 fallback 到舊的 `LINE_ALLOWED_USER_ID`，再 fallback 到 `LINE_USER_ID`。
- 另提供 token 保護的 HTTP JSON 查詢端點 `GET /explore-flights-price`，讓 LINE 以外的 client（例如 iPhone 捷徑／Apple Intelligence 經由 Siri）查詢同一份結果；詳見「HTTP 查詢」。
- fast-flights 相鄰出發日查詢間隔與重試延遲加入隨機 jitter（基準 × U(2/3, 4/3)：預設 1.5 秒→1.0～2.0 秒、2.0 秒→約 1.33～2.67 秒），降低固定節奏特徵；這不保證避免 Google 驗證頁或限流。

## LINE 會收到什麼

- 一份橫向滑動訊息（carousel），依總價由低到高排列，最多 8 天。
- 每頁含航線與航空公司、去程日期／起飛與抵達時間、回程日期、來回總價（TWD）、資料來源、查詢時間，以及「查看 Google Flights」按鈕。
- 價格是 Google Flights 顯示的**來回總價（含稅／費）**；fast-flights 不提供回程航班明細，回程只顯示查詢用的日期，實際明細與開票以 Google Flights 為準。
- 每個機器人訊息（含指令回覆、錯誤訊息、歡迎訊息、carousel）都附 quick reply 按鈕：按鈕標籤為「立即查詢」，按下後送出文字 `/查詢`。allowlist 內使用者加入好友或解除封鎖時，會收到歡迎訊息與指令清單及同一顆按鈕。
- 沒有符合條件的機票時：排程不推播；`/查詢` 回覆「今日無符合條件的推播內容。」（需要先爬蟲時，會在「查詢中」ACK 之後以 push 收到）。
- 部分日期查價失敗時，推播成功結果並在 carousel 尾端加一頁「⚠️ 部分日期查價失敗」；全部失敗時排程不推播，`/查詢` 回覆「查詢暫時無法完成，請稍後再試。」（若已送 ACK 則以 push 傳送）。
- 查詢次數用盡且當天沒有快取時，回覆「查價額度已用盡，請明天再試。」；如果已有快取，仍會回傳快取結果。
- 每日推播依 allowlist 順序首次出現的有效條件分組；某組失敗或額度用盡不影響其他組。個別使用者推播失敗不影響其他人；當天不重試失敗者。
- 排程若在推播途中被服務關閉中斷，下次啟動可能再補送一次同一批（at-least-once）；`/查詢` 的 ACK reply 失敗仍會繼續搜尋並以 push 送結果；若 LINE 已收到但回應遺失，可能重複一次。這些是外部 API 無 idempotency key 的限制。

## LINE 中文 slash 指令與個人設定

LINE 沒有原生 slash 指令選單，因此本章指令是以文字訊息解析（支援前後空白）；所有指令僅 allowlist 使用者可用，名單外使用者對任何指令完全靜默。

| 指令 | 行為 |
| --- | --- |
| `/查詢` | 以目前有效設定查詢；同日同有效條件已有快取時直接 reply 回傳，需要實際爬 Google Flights 時先以 reply 回「查詢中，完成後會再傳送結果。」，完成後改用 push 傳結果（搜尋失敗／無結果／額度用盡訊息也以 push 傳送）。若 provider 未設定、無有效出發日，或預檢額度已用盡且無快取，直接 reply 對應狀態訊息，不發 ACK。 |
| `/目的地` | 顯示目前有效目的地（個人設定或 config 預設）與出發地。 |
| `/目的地 <3碼IATA>` | 設定自己的目的地，例如 `/目的地 FUK`；大小寫與前後空白會正規化為大寫 3 碼，且不得等於 config 的 `origin`。 |
| `/天數` | 顯示目前有效旅遊天數（含夜數說明）。 |
| `/天數 <N>` | 設定自己的旅遊天數為整數 `2 <= N <= 目前有效搜索天數`（最大 14）；`N` 只接受 ASCII 數字，前後空白可忽略。 |
| `/日期` | 顯示目前有效搜索日期區間與含頭尾天數。 |
| `/日期 <開始> <結束>` | 設定自己的搜索日期區間，格式嚴格 `YYYY-MM-DD`；含頭尾不得超過 14 天、開始不得晚於結束，且合併目前有效 `trip_days` 後必須 `trip_days <= 區間天數`。 |
| `/重設` | 清除自己的目的地／天數／日期個人設定，回覆 config 預設與當日動態預設日期。 |

- 所有設定指令會先以「與目前其他設定合併後的候選有效條件」完整驗證，再寫入；驗證失敗回覆錯誤且**不改動既有設定、不呼叫 provider、不消耗每日額度**。例如已有天數 10，`/日期` 設 7 天區間會被拒絕；1 天區間因 `trip_days >= 2` 也無法通過。
- `/目的地`、`/天數`、`/日期` 不帶參數只顯示，不寫入；`/重設` 清除全部個人 override。
- 個人設定存在 SQLite（key 為 `channel:user_id`，例如 `line:Uxxx`、`telegram:<chat id>`），服務重啟後保留。schema 版本提升時會 drop 可重建的儲存資料重來，不寫 migration。
- 舊的非 slash 文字指令（「立即查詢」「天數 N」「天數」「重設天數」）已移除；收到時靜默不回覆、不改設定、不查價、不扣次。未知 slash 指令或其他文字同樣靜默；已知指令參數格式錯誤則回覆錯誤訊息。

## 設定

`config.json` 範例：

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

- `origin`／`destination`：IATA 機場 3 碼，需不同；`destination` 與 `trip_days` 是未設定個人 override 時的預設值。
- 搜索日期不再由 config 設定：`date_start`／`date_end` 已移除且視為不支援的 key，留著會啟動失敗。預設搜索區間固定由執行當日動態計算（今天 + 1 個日曆月起到 +13 天止，共 14 天）；要固定區間請由聊天室 `/日期` 或 API 的 `date_start`／`date_end` 指定。
- `trip_days`：包含出發日的總天數，`6`＝6 天 5 夜；回程＝出發日＋(`trip_days` - 1)。必須是整數 `2..14`，且不得大於有效搜索天數；這是未設定個人天數者的預設值。
- `airlines`：IATA 航空公司 2 碼 allowlist；只會顯示清單內的可見航空公司。allowlist 是上限，不保證每條航線都有這些航空公司的直飛。
- `daily_search_limit`：每日實際呼叫 Google Flights 的搜尋次數上限，範圍 1～1000；程式未設定時與 `config.example.json` 預設皆為 10，本機目前的 `config.json` 設為 20。全體 allowlist 使用者與 HTTP API 共用，排程也計次；每個相異有效條件組合（LINE 個人設定或 API 參數合併後的 origin／destination／date_start／date_end／trip_days）實際呼叫 provider 的搜尋各計 1 次，快取命中不計。次數存在 SQLite，服務重啟不會重置，跨日歸零；claim 在呼叫 provider 前計次，provider 失敗仍已計 1 次。
- 舊的 `destinations_file`／`origin_airports`／`default_trip_days`／`exchange_rates_to_twd`／`search_window_days`／`monitors` 等 key 不再支援，留著會啟動失敗。

### LINE 使用者 allowlist

`.env`：

```sh
LINE_CHANNEL_SECRET=...
LINE_CHANNEL_ACCESS_TOKEN=...
LINE_ALLOWED_USER_IDS=Uxxxxxxxx,Uyyyyyyyy
```

- `LINE_ALLOWED_USER_IDS` 用逗號分隔；空白會被忽略、重複會去重、順序保留。
- 未設定或空白時，依序 fallback 到 `LINE_ALLOWED_USER_ID`、`LINE_USER_ID`（舊的單人設定）。
- 名單為空時 fail closed：服務可以啟動，但不會回覆訊息，也不會推播。
- 名單內所有人共用 `origin` 與 `airlines`，但 `destination`／`trip_days`／搜索日期區間可用 slash 指令各自覆寫；未設定或 `/重設` 後使用 config 預設與當日動態預設日期。
- 新名單要包含原本的推播使用者。若舊的 `LINE_USER_ID`（推播對象）與 `LINE_ALLOWED_USER_ID`（指令對象）不同，只放指令使用者會讓每日推播改送到另一個人；必要時把兩者都放進 `LINE_ALLOWED_USER_IDS`。
- 名單為空或 LINE 未設定時，排程不會 claim 當日 schedule slot，也不會寫 `schedule_runs`；修正設定後，30 秒一次的 catch-up 會補跑。這種情況只看得到 log warning，DB 不會有 `no_recipients`／`line_unconfigured` 狀態列。
- LINE 官方帳號的 push 訊息額度以收件人數計算；allowlist 目前預期 2～3 人，請確認你的 LINE 方案足夠每日推播。另外 `/查詢` 遇到需要爬蟲時會多送一則結果 push（ACK 是 reply），也會計入 push 額度。

## Telegram

bot 同時支援 Telegram（long polling，不需 HTTPS tunnel）。Telegram 與 LINE 共用同一套查價管線、當日快取與每日額度，每日推播同時送到兩個管道的名單。

`.env`：

```sh
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
TELEGRAM_ALLOWED_CHAT_IDS=123456789,987654321
```

- `TELEGRAM_BOT_TOKEN`：從 BotFather 取得；空白＝Telegram 停用（不 poll、不推播、不回覆，LINE 與 HTTP 照常運作）。
- `TELEGRAM_ALLOWED_CHAT_IDS`：逗號分隔的 chat id 名單；空白會被忽略、重複去重。名單外 chat 完全靜默（與 LINE 一致）。
- Telegram 使用英文 slash 指令（LINE 維持中文指令），個人設定與 LINE 各自獨立（`telegram:<chat id>`）；指令語意與 LINE 對應指令相同：
  - `/query`：立即查詢目前設定
  - `/destination [3碼IATA]`：查看或設定目的地
  - `/days [N]`：查看或設定旅遊天數
  - `/dates [開始] [結束]`：查看或設定搜索日期區間
  - `/reset`：清除個人設定，回復預設
  - `/start`：歡迎訊息與指令清單
- Telegram 啟動 polling 時會自動呼叫 `setMyCommands` 註冊 6 個英文指令加繁體中文描述的選單，使用者輸入 `/` 或按選單即可點選；註冊失敗只記 warning，不影響 polling。群組指令的 `@botname` 後綴會自動剝除。舊的 Telegram 中文 slash 指令（`/查詢` 等）與 LINE 上的英文指令都視為未知指令靜默。
- Telegram 設定指令不帶參數時改為互動式（同訊息帶參數仍直接設定，例如 `/destination FUK`、`/days 6`、`/dates 2027-02-08 2027-02-21`）：
  - `/destination`、`/days`：回覆目前有效值與可輸入格式（`/days` 顯示目前搜索天數允許的整數範圍）並附 `ForceReply` 輸入框；使用者下一則訊息即為新值，驗證成功後更新並回覆，失敗回錯誤並清除待填。
  - `/dates`：先回覆目前區間與開始日格式提示，並以 Reply keyboard 顯示今天 +1 個月起 14 天的開始日按鈕；選定（按鈕或手動輸入）開始日後，再顯示開始日起 14 天的結束日按鈕；按鈕文字為 `YYYY-MM-DD`，也可手動輸入任意合法日期。結束日驗證成功才寫入，成功或失敗皆清除待填並移除鍵盤。
  - 待填狀態每 chat 同時最多一筆，只存在記憶體、服務重啟即清空；待填期間下一則一般文字視為輸入，任何 slash 指令（含 `/start`、`/query`、`/reset`）會先取消待填再照原行為處理；驗證失敗或 slash 取消後需重新送設定指令。LINE 不套用此互動流程。
  - Telegram 用戶端不支援由 bot 把指令自動填入原本的訊息輸入框；點擊選單指令或訊息內被標成指令的 `/query` 等文字仍會立即送出（平台行為）。
- 呈現方式：查詢結果以精簡摘要呈現（出發日、航空公司、來回總價），明細（航線、去程時間／時長、回程日）收在 `parse_mode="HTML"` 的 `<blockquote expandable>` 內預設收合；正文不顯示原始 booking URL，前 8 筆每筆附「查看 YYYY-MM-DD 航班」的 URL inline 按鈕，按鈕每列最多 2 顆。狀態訊息一般為純文字（Telegram 設定提示另附 ForceReply／Reply keyboard，見上）；Telegram 沒有 LINE 的 quick reply 或 inline callback 指令按鈕。
- 個人設定以 `(channel, user_id)` 為 key（LINE 用 `line:Uxxx`、Telegram 用 `telegram:<chat id>`），兩者是不同 namespace，不會互相覆蓋。
- 每日額度為全域共用：Telegram 查詢會消耗與 LINE 相同的 `daily_search_limit`（快取命中不計）。
- Telegram 去重用 `getUpdates` 的 `update_id` offset（啟動時從 SQLite 還原）；Telegram 回應遺失或極窄窗的 crash 仍可能重複一次，與 LINE 的 at-least-once 限制相同。

## HTTP 查詢

`GET /explore-flights-price` 回傳與 LINE `/查詢` 同一管線的結果，格式為機器可讀的 JSON，給 LINE 以外的 client 使用。舊的 `GET /query` 已移除（回 404）。

呼叫時可帶下列**選填 query string 參數**；未帶的參數各自 fallback：`destination` → config 的 `destination`、`trip_days` → config 的 `trip_days`、`date_start`／`date_end` → 當日動態預設日期（今天+1個月起、+13天止）。API 不讀取也不修改 LINE 使用者個人設定；若合併後的條件與某位 LINE 使用者的有效條件相同，會共用當日快取與額度。

| 參數 | 說明 |
| --- | --- |
| `destination` | IATA 3 碼；先去除前後空白再轉大寫（`kix` → `KIX`），不得等於 config `origin`。 |
| `trip_days` | ASCII 整數字串；`2 <= trip_days <= 搜索天數`（搜索區間最多 14 天，因此實質上限 14）。 |
| `date_start` | 嚴格 `YYYY-MM-DD`；與 `date_end` 合計含頭尾不得超過 14 天。 |
| `date_end` | 嚴格 `YYYY-MM-DD`；開始不得晚於結束。 |

- 參數會先與 fallback 合併成完整條件再驗證。只帶單邊日期時，另一邊會用當日動態預設值；合併結果若不合法（例如只帶 `date_start=2027-02-08` 而預設 `date_end` 較早，或只帶較晚的 `date_end` 導致區間超過 14 天），同樣回 HTTP 400，因此自訂區間通常需同時帶 `date_start` 與 `date_end`。
- 參數驗證失敗：回 **HTTP 400** JSON，例如 `{"error":"invalid_query_parameters","message":"...","field":"trip_days"}`（`field` 表示出錯欄位）。不呼叫 provider、不計額度、不送 LINE 訊息。
- 查詢驗證順序：`.env` 未設定 `HTTP_QUERY_TOKEN` → **503**；未帶或錯誤 `Authorization: Bearer` token → **401**；參數合併驗證失敗 → **400**；合法才進入搜尋並在完成後一律回 **200**（用 `status` 區分）。
- 重複的 query 參數採最後一個值；未知 query 參數忽略。

設定 `.env`：

```sh
# HTTP 查詢 token；空白＝未設定，端點會回 503（fail closed）
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
```

呼叫方式：

```sh
# 全部 fallback（config destination/trip_days + 當日動態預設 14 天日期）
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  http://127.0.0.1:8080/explore-flights-price

# 只覆寫目的地（其餘 fallback）
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix"

# 完整覆寫
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix&trip_days=6&date_start=2027-02-08&date_end=2027-02-21"
```

經 ngrok 對外時（reserved domain 視實際設定）：

```sh
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  -H "ngrok-skip-browser-warning: 1" \
  "https://<你的-ngrok-domain>/explore-flights-price?destination=FUK"
```

回應契約：

- 所有「查詢有完成」的狀態（含額度用盡、無結果）都回 **HTTP 200**，用 `status` 欄位區分：`results`／`quota_exhausted`／`unconfigured`／`no_results`／`error`；非 `results` 狀態附人類可讀的 `message`（`error` 另附 `error_message` 細節）。
- `status=results` 時，`offers` 為**每個出發日最便宜一筆、全部日期**（不套用 LINE carousel 的前 8 天上限），依總價排序；每筆含 `origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`departure_time`／`arrival_time`／`duration_minutes`／`total_price_twd`／`booking_url`／`source`／`queried_at`。
- `failed_dates` 是查價失敗的出發日；**不在 `offers` 也不在 `failed_dates` 的出發日＝查價完成但無符合條件的航班**。
- 查詢只讀結果：不會觸發任何 LINE 訊息。
- 同一天已有相同有效條件的快取（不論快取由 LINE 或 HTTP 查詢產生）直接回快取，不打 Google Flights、不計額度。

### iPhone 捷徑（Shortcuts／Siri）設定

在「捷徑」app 新增捷徑，加入「取得 URL 內容」（Get Contents of URL）動作：

1. URL 填 `https://<你的-ngrok-domain>/explore-flights-price`（可自行加上 query 參數，例如 `?destination=FUK&trip_days=6`）。
2. 展開動作，方法保持 `GET`。
3. Headers 加兩條：
   - `Authorization`：`Bearer <HTTP_QUERY_TOKEN>`
   - `ngrok-skip-browser-warning`：`1`（ngrok 免費方案的瀏覽器警告頁保險；少了它，若請求被判定為瀏覽器會拿到 HTML 警告頁而非 JSON）
4. 執行後回傳的 JSON 可接「取得字典值」（Get Dictionary Value）取 `status`／`offers` 等欄位。
5. 命名後可用 Siri 說「執行〈捷徑名稱〉」觸發。

已知行為：

- **冷查詢延遲**：當天尚無快取時（09:00 排程前、或服務重啟後第一次查詢），依 `trip_days` 不同最多查 13 個出發日（`trip_days=6` 時 9 個出發日），真實搜尋約需數十秒；09:00 排程與啟動 catch-up 會暖快取，之後的查詢都走快取、幾乎秒回。捷徑等太久可能逾時失敗，屬已知限制。
- 每日額度與 LINE 共用：HTTP 查詢也會消耗 `daily_search_limit`（快取命中不計）。

## 本機啟動

需要 Python 3.10 以上。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
cp config.example.json config.json
cp .env.example .env
.venv/bin/python -m travelbot
```

> 既有安裝的 `config.json` 若是舊格式，部署前請移除其中的 `date_start`／`date_end`（並確認 `trip_days` 為 2～14），否則服務會啟動失敗。

預設只監聽 `127.0.0.1:8080`，健康檢查 `http://127.0.0.1:8080/health`。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

fast-flights 的真實網路呼叫不在 unit test 內；需要時另外做 live smoke test（`scripts/live_behavior_check.py`）。

## 已知限制

- 當日快取只存在記憶體；服務重啟後同一天可能重新查詢，結果可能與重啟前不同。快取只用於成功的搜尋結果（`error`／`no_results` 不快取）。
- 快取與查詢鎖只在單一 service process 內有效；請維持單一 uvicorn process，不要使用多 worker。
- 預設搜索日期會隨當日日期變動：同一天內固定，跨日後未設定個人日期的使用者會取得新的 14 天區間；個人用 `/日期` 設定的固定日期不隨日期重算，`/重設` 後才回到動態預設。時區以 config `timezone`（預設 Asia/Taipei）為準。
- Google Flights 可能以驗證頁限流，這是外部來源風險，不是程式錯誤；jitter 只降低固定節奏特徵，不保證避免驗證頁或限流。
- 多使用者每日推播會按收件人數消耗 LINE push 額度；額度用盡時該次推播會失敗。同日不同有效條件各自搜尋時會增加 Google Flights 請求數與整輪排程時間，並分別消耗每日共用額度；每日共用額度沒有 per-group 保留，分組依 allowlist 順序執行。
- 個人設定（目的地／天數／日期）持久化在 SQLite；當日結果快取仍只在記憶體，重啟後消失。schema 版本提升會 drop 可重建的儲存資料重來（不寫 migration）。
- 舊 `/query` 與舊中文文字指令已移除，既有 iPhone 捷徑／client 需改用 `/explore-flights-price` 與新 slash 指令；Telegram 的舊中文 slash 指令（`/查詢` 等）也不再有效，改使用英文指令。
- 中斷後的排程補送與 reply／push fallback 都是 at-least-once，可能重複一次。
- Quick reply 按鈕主要支援 LINE iOS／Android；桌面版可能不顯示，仍可直接輸入 `/查詢`。
- `GET /explore-flights-price` 經 ngrok 對外公開，僅由單一靜態 token 保護；沒有 per-client 金鑰或嘗試次數鎖定，token 外洩時直接更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟即可。
