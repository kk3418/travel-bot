# HTTP 查詢 API

`GET /explore-flights-price` 回傳與 LINE／Telegram `/result` 同一管線的 JSON 結果，使用 `HTTP_QUERY_TOKEN` 靜態 Bearer token（與設定網頁的 token 體系分離，網頁長效 token 不能用於本端點）。參數皆選填，省略時：`destination` → config `destination`、`airlines` → 不限航空、`date_start`／`date_end` → 當日動態預設（明天／+7 天）、`max_stops` → 不限。API 不讀寫個人設定、不受個人「回傳筆數」影響（維持最多 25 筆）；相同有效條件與聊天查詢共用當日快取；限流方面本端點無使用者身分，整個端點以一個固定 pseudo-user key 共用同一套 per-user 滑動視窗（見 `overview.md`）。

## 參數

| 參數 | 說明 |
| --- | --- |
| `destination` | IATA 3 碼（trim 後轉大寫），不得等於 config `origin`。 |
| `airlines` | 選填，逗號分隔的 2 碼航空代碼（trim／轉大寫／去重／排序），作為本地限制清單（比對規則見 `overview.md` 查詢管線）；省略＝不限航空。空值或含非法代碼回 400 `field=airlines`。 |
| `date_start` | 出發日，嚴格 `YYYY-MM-DD`；今天起可查，早於今天回 400。 |
| `date_end` | 回程日，嚴格 `YYYY-MM-DD`；不得早於 `date_start`（同日允許）；無區間上限。 |
| `max_stops` | 選填轉機上限：trim 後為 `0`／`1`／`2` 才接受（`1`／`2` 含較少轉機與直飛），其他值（如 `3`、`-1`、`01`、`+1`、`1.5`、`abc`）回 400 `field=max_stops`；未帶或空字串＝不限。 |

- 未知參數忽略；重複參數取最後一個。
- 參數先合併生效（含預設值）再驗證；只帶單邊日期時另一邊用當日動態預設，合併結果不合法同樣回 400，自訂區間通常需同時帶 `date_start` 與 `date_end`。

## 驗證順序與狀態

1. `.env` 未設 `HTTP_QUERY_TOKEN` → **503**
2. 未帶或錯誤 `Authorization: Bearer` → **401**
3. 參數驗證失敗 → **400**（`{"error":"invalid_query_parameters","message":"...","field":"..."}`，不呼叫 provider、不計限流）
4. 合法查詢先看當日快取，命中直接回 200（不計限流）；需要實際搜尋時若本端點的限流視窗已達上限回 **429** `{"error":"rate_limited","message":"查詢次數過多，請稍後再試。"}`（不呼叫 provider、不計數）。cache miss 時呼叫 provider 一次（記 1 次限流事件）。
5. 其餘一律回 200，用 `status` 區分。

## 回應契約

- `status` 為 `results`／`unconfigured`／`no_results`／`error`；非 `results` 附可讀 `message`（`error` 另附 `error_message`）。
- `results` 的 `offers` 最多 25 筆（總價升冪），欄位：`origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`airline_tag`／`departure_time`／`arrival_time`／`duration_minutes`／`return_departure_time`／`return_arrival_time`／`return_duration_minutes`／`total_price_twd`／`stops`／`booking_url`／`source`／`queried_at`。`return_departure_time`／`return_arrival_time`（`"HH:MM:SS"` 或 `null`）與 `return_duration_minutes`（正整數或 `null`）為 additive 欄位且固定存在：來源有回傳回程 leg（Skyscanner）時有值，無回程時間（Google Flights／缺資料）時為 `null`；既有 `departure_time`／`arrival_time` 維持 `HH:MM:SS`。
- 本端點使用系統預設來源 **Skyscanner**：`source` 為 `Skyscanner`、`booking_url` 為 Skyscanner 搜尋頁 URL（`max_stops`／航空限制在本地過濾，不編碼於 URL）；明確在設定頁改選 Google Flights 的個人查詢才用 Google Flights。
- `stops`（additive 整數）＝實際去程轉機次數（不限航班時可為 3 以上）；`airline`／`airline_code`／`airline_tag` 的語意見 `overview.md` 查詢管線（例如 NH 行銷／長榮承攬時 `airline_code="NH"`、`airline="全日空航空"`、`airline_tag="承攬：長榮航空"`；`airlines=NH` 或 `airlines=BR` 均可查到）。API 一律回完整 tag（精簡 tag「承攬」只是訊息／頁面呈現的降級）。
- `failed_dates` 為查價失敗的日期（ISO 字串）；不在 `offers` 也不在 `failed_dates` 代表查價完成但無符合航班。
- 查詢只讀結果，不送聊天訊息。

## 呼叫範例

```sh
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix&date_start=2027-02-08&date_end=2027-02-15"
# 省略 airlines 即不限航空；要限制時加 &airlines=CI,BR
# 省略 max_stops 即不限轉機；要限制時加 &max_stops=0（直飛）、1 或 2
# 經 ngrok 對外時另加 -H "ngrok-skip-browser-warning: 1"
```

## iPhone 捷徑（Shortcuts／Siri）

新增捷徑 →「取得 URL 內容」：URL 填 `https://<你的-ngrok-domain>/explore-flights-price`（可加 query 參數），方法 `GET`，Headers 加 `Authorization: Bearer <HTTP_QUERY_TOKEN>` 與 `ngrok-skip-browser-warning: 1`；執行後用「取得字典值」取 `status`／`offers`（HTTP 429＝短時查詢過多，稍後再試）。一次查詢只查單一來回日期與一個 `max_stops`，可能數十秒，捷徑過長可能逾時；同日相同條件的其他查詢會共用快取。
