# 低價機票提醒 LINE Bot

## 這個 bot 在做什麼

- 只搜尋 **一條來回航線**，航線、出發日期區間、來回天數與航空公司 allowlist 都放在 `config.json`。
- 每天早上 09:00（台北時間）針對區間內每個出發日，用 fast-flights 查一次 Google Flights 來回票價；把每個出發日最便宜的一筆，依總價取前 8 天推播到 LINE。
- 目前的範例設定：`TPE → FUK`、出發日 `2027-02-08`～`2027-02-22`、`trip_days=6`（6 天 5 夜，回程＝出發日＋5）、航空公司 `CI/BR/JL/CX/JX/IT`。
- 同一天第一次有結果後，結果會快取在記憶體；後續同條件查詢回傳完全相同的 carousel，不再呼叫 Google Flights，也不消耗查詢次數。服務重啟後快取消失，同一天可能重新查詢。
- 在 LINE 傳「立即查詢」或點訊息下方的 quick reply 按鈕，可隨時查詢；每日查詢次數預設 10 次（`daily_search_limit`），全體 allowlist 使用者共用。只有實際呼叫 Google Flights 的搜尋才計次；快取命中不計。
- 多使用者：`.env` 的 `LINE_ALLOWED_USER_IDS` 設定允許的 LINE userId。名單內所有人共用同一份搜尋設定，也都會收到同一份每日推播；名單外使用者完全靜默。未設定新變數時會 fallback 到舊的 `LINE_ALLOWED_USER_ID`，再 fallback 到 `LINE_USER_ID`。
- 只找直飛（`max_stops=0`）；早於今天的出發日會自動跳過；日期區間最多 31 天。
- 另提供 token 保護的 HTTP JSON 查詢端點 `GET /query`，讓 LINE 以外的 client（例如 iPhone 捷徑／Apple Intelligence 經由 Siri）也能查詢同一份結果；詳見「HTTP 查詢」。

## LINE 會收到什麼

- 一份橫向滑動訊息（carousel），依總價由低到高排列，最多 8 天。
- 每頁含航線與航空公司、去程日期／起飛與抵達時間、回程日期、來回總價（TWD）、資料來源、查詢時間，以及「查看 Google Flights」按鈕。
- 價格是 Google Flights 顯示的**來回總價（含稅／費）**；fast-flights 不提供回程航班明細，回程只顯示查詢用的日期，實際明細與開票以 Google Flights 為準。
- 每個機器人訊息都附「立即查詢」quick reply 按鈕；allowlist 內使用者加入好友或解除封鎖時，會收到歡迎訊息與同一顆按鈕。
- 沒有符合條件的機票時：排程不推播；「立即查詢」回覆「今日無符合條件的推播內容。」。
- 部分日期查價失敗時，推播成功結果並在 carousel 尾端加一頁「⚠️ 部分日期查價失敗」；全部失敗時排程不推播，「立即查詢」回覆「查詢暫時無法完成，請稍後再試。」。
- 查詢次數用盡且當天沒有快取時，回覆「查價額度已用盡，請明天再試。」；如果已有快取，仍會回傳快取結果。
- 每日推播會發給 allowlist 內所有使用者，內容相同。個別使用者推播失敗不影響其他人；當天不重試失敗者。
- 排程若在推播途中被服務關閉中斷，下次啟動可能再補送一次同一批（at-least-once）；「立即查詢」若 LINE reply 失敗會改用 push；若 LINE 已收到但回應遺失，可能重複一次。這些是外部 API 無 idempotency key 的限制。

## 設定

`config.json` 範例：

```json
{
  "timezone": "Asia/Taipei",
  "schedule": { "daily_at": "09:00" },
  "origin": "TPE",
  "destination": "FUK",
  "date_start": "2027-02-08",
  "date_end": "2027-02-22",
  "trip_days": 6,
  "airlines": ["CI", "BR", "JL", "CX", "JX", "IT"],
  "daily_search_limit": 10,
  "state_file": "data/travelbot.sqlite3"
}
```

- `origin`／`destination`：IATA 機場 3 碼，需不同。
- `date_start`／`date_end`：出發日區間，含頭尾，最多 31 天。
- `trip_days`：包含出發日的總天數，`6`＝6 天 5 夜；回程＝出發日＋(`trip_days` - 1)。
- `airlines`：IATA 航空公司 2 碼 allowlist；只會顯示清單內的可見航空公司。allowlist 是上限，不保證每條航線都有這些航空公司的直飛；例如 TPE→FUK 直飛目前可能只有部分航空公司。
- `daily_search_limit`：每日實際呼叫 Google Flights 的搜尋次數上限，預設 10，範圍 1～1000；全體 allowlist 使用者共用，排程也計次，快取命中不計。次數存在 SQLite，服務重啟不會重置，跨日歸零。
- 舊的 `destinations_file`／`origin_airports`／`default_trip_days`／`exchange_rates_to_twd` 等 key 不再支援，留著會啟動失敗。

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
- 名單內所有人共用同一份 `config.json` 搜尋條件；本次沒有個人化設定。
- 新名單要包含原本的推播使用者。若舊的 `LINE_USER_ID`（推播對象）與 `LINE_ALLOWED_USER_ID`（指令對象）不同，只放指令使用者會讓每日推播改送到另一個人；必要時把兩者都放進 `LINE_ALLOWED_USER_IDS`。
- 名單為空或 LINE 未設定時，排程不會 claim 當日 schedule slot，也不會寫 `schedule_runs`；修正設定後，30 秒一次的 catch-up 會補跑。這種情況只看得到 log warning，DB 不會有 `no_recipients`／`line_unconfigured` 狀態列。
- LINE 官方帳號的 push 訊息額度以收件人數計算；allowlist 目前預期 2～3 人，請確認你的 LINE 方案足夠每日推播。

## HTTP 查詢

`GET /query` 回傳與「立即查詢」同一管線的結果（同 `config.json` 條件、同日快取、共用 `daily_search_limit` 額度），格式為機器可讀的 JSON，給 LINE 以外的 client 使用。

設定 `.env`：

```sh
# HTTP 查詢 token；空白＝未設定，端點會回 503（fail closed）
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
```

呼叫方式：

```sh
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  http://127.0.0.1:8080/query
```

經 ngrok 對外時（reserved domain 視實際設定）：

```sh
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  -H "ngrok-skip-browser-warning: 1" \
  https://<你的-ngrok-domain>/query
```

回應契約：

- 所有「查詢有完成」的狀態（含額度用盡、無結果）都回 **HTTP 200**，用 `status` 欄位區分：`results`／`quota_exhausted`／`unconfigured`／`no_results`／`error`；非 `results` 狀態附人類可讀的 `message`（`error` 另附 `error_message` 細節）。
- `status=results` 時，`offers` 為**每個出發日最便宜一筆、全部日期**（不套用 LINE carousel 的前 8 天上限），依總價排序；每筆含 `origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`departure_time`／`arrival_time`／`duration_minutes`／`total_price_twd`／`booking_url`／`source`／`queried_at`。
- `failed_dates` 是查價失敗的出發日；**不在 `offers` 也不在 `failed_dates` 的出發日＝查價完成但無符合條件的航班**。
- 驗證失敗：未帶或錯誤 token → **401**；`.env` 未設定 `HTTP_QUERY_TOKEN` → **503**。兩者都不執行查詢、不計額度。
- 查詢只讀結果：不會觸發任何 LINE 訊息。
- 同一天已有快取（不論快取由 LINE 或 HTTP 查詢產生）直接回快取，不打 Google Flights、不計額度。

### iPhone 捷徑（Shortcuts／Siri）設定

在「捷徑」app 新增捷徑，加入「取得 URL 內容」（Get Contents of URL）動作：

1. URL 填 `https://<你的-ngrok-domain>/query`。
2. 展開動作，方法保持 `GET`。
3. Headers 加兩條：
   - `Authorization`：`Bearer <HTTP_QUERY_TOKEN>`
   - `ngrok-skip-browser-warning`：`1`（ngrok 免費方案的瀏覽器警告頁保險；少了它，若請求被判定為瀏覽器會拿到 HTML 警告頁而非 JSON）
4. 執行後回傳的 JSON 可接「取得字典值」（Get Dictionary Value）取 `status`／`offers` 等欄位。
5. 命名後可用 Siri 說「執行〈捷徑名稱〉」觸發。

已知行為：

- **冷查詢延遲**：當天尚無快取時（09:00 排程前、或服務重啟後第一次查詢），15 個出發日的真實搜尋約需 **40～60 秒**；09:00 排程與啟動 catch-up 會暖快取，之後的查詢都走快取、幾乎秒回。捷徑等太久可能逾時失敗，屬已知限制。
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

預設只監聽 `127.0.0.1:8080`，健康檢查 `http://127.0.0.1:8080/health`。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

fast-flights 的真實網路呼叫不在 unit test 內；需要時另外做 live smoke test（`scripts/live_behavior_check.py`）。

## 已知限制

- 當日快取只存在記憶體；服務重啟後同一天可能重新查詢，結果可能與重啟前不同。
- 只有成功的搜尋結果會進當日快取；查詢失敗（`error`）或查無符合航班（`no_results`）不會快取，同一天每次重試都會重新搜尋並計入 `daily_search_limit`。HTTP 端點讓重試變得更容易，失敗的日子裡請避免連續重試把額度燒完。
- 快取與查詢鎖只在單一 service process 內有效；請維持單一 uvicorn process，不要使用多 worker。
- Google Flights 可能以驗證頁限流，這是外部來源風險，不是程式錯誤。
- 多使用者每日推播會按收件人數消耗 LINE push 額度；額度用盡時該次推播會失敗。
- 中斷後的排程補送與 reply／push fallback 都是 at-least-once，可能重複一次。
- Quick reply 按鈕主要支援 LINE iOS／Android；桌面版可能不顯示，仍可直接輸入「立即查詢」。
- `GET /query` 經 ngrok 對外公開，僅由單一靜態 token 保護；沒有 per-client 金鑰或嘗試次數鎖定，token 外洩時直接更換 `.env` 的 `HTTP_QUERY_TOKEN` 並重啟即可。
