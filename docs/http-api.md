# HTTP 查詢 API

`GET /explore-flights-price` 回傳與 LINE／Telegram `/result` 同一管線的 JSON 結果，使用 `HTTP_QUERY_TOKEN` 靜態 Bearer token。LINE／Telegram 共用設定網頁使用 `/api/line-web/*` 路徑與短效換 7 天長效 token 體系（見 `web-settings.md`），認證與本端點分離；網頁長效 token 不能用於本端點。參數皆選填，省略時：`destination` → config `destination`、`airlines` → **不限航空公司**（搜尋全部，不帶 airline filter）、`date_start` → 當日動態預設出發日（明天）、`date_end` → 當日動態預設回程日（出發 +7 天）、`max_stops` → **不限轉機次數**。API 不讀寫個人設定，亦不受個人「回傳筆數」設定影響（維持最多 25 筆）；相同有效條件與聊天查詢共用快取、短時限流與每日額度。

## 參數

| 參數 | 說明 |
| --- | --- |
| `destination` | IATA 3 碼（trim 後轉大寫），不得等於 config `origin`。 |
| `airlines` | 選填，逗號分隔的 2 碼航空代碼（trim／轉大寫／去重／排序）；有帶時作為**本地**限制清單：Google Flights 查詢仍不帶 airline filter，抓回全部結果後以「任一段的行銷或承攬航空任一在所選清單內」即接受（A 行銷／B 承攬的共享班號選 A 或選 B 都會回傳，B 不需在清單或對照表；多段其他段不要求；所有段皆無符合或任一段 raw 行銷／承攬無法辨識則略過）。**省略時不限航空公司**（同樣不帶 airline filter，接受結構合法行程與聯營）。空值或含非法代碼回 400 `field=airlines`。 |
| `date_start` | 出發日，嚴格 `YYYY-MM-DD`；今天起可查，早於今天回 400。 |
| `date_end` | 回程日，嚴格 `YYYY-MM-DD`；不得早於 `date_start`（同日允許）；無區間上限。 |
| `max_stops` | 選填轉機上限：`0`＝只直飛、`1`＝最多轉機 1 次（含直飛）、`2`＝最多轉機 2 次（含直飛／1 次）；未帶或 trim 後空字串＝不限。前後空白會 trim，trim 後為 `0`／`1`／`2` 才接受，其他值（如 `3`、`-1`、`01`、`+1`、`1.5`、`abc`）回 400 `field=max_stops`。實際轉機次數依去程 segments 計算並本地過濾不超過上限；此端點預設使用 Skyscanner，parser 對去回程兩腿都套用上限（若使用者另選 Google Flights，回程依賴 Google 對兩腿套用同一上限）。 |

- 未知參數忽略；重複參數取最後一個。
- 參數先合併生效（含預設日期與預設值）再驗證；只帶單邊 `date_start`／`date_end` 時另一邊用當日動態預設，合併結果不合法同樣回 400，因此自訂區間通常需同時帶 `date_start` 與 `date_end`。

## 驗證順序與狀態

1. `.env` 未設 `HTTP_QUERY_TOKEN` → **503**
2. 未帶或錯誤 `Authorization: Bearer` → **401**
3. 參數驗證失敗 → **400**（`{"error":"invalid_query_parameters","message":"...","field":"..."}`，不呼叫 provider、不計額度、不送聊天訊息）
4. 合法查詢先看當日快取（key 含 `max_stops`），快取命中直接回 200；需要實際搜尋時若短時限流已達上限回 **HTTP 429** `{"error":"rate_limited","message":"查詢次數過多，請稍後再試。"}`（不呼叫 provider、不扣每日額度、不新增搜尋事件）。每次 cache miss 只以當次有效 `max_stops`（未帶＝不限）呼叫 provider 一次，不再有直飛→轉機 fallback；該次呼叫計 1 次每日額度與 1 次限流事件，`no_results` 不快取（被每日額度擋下回 200 `quota_exhausted`）。若 provider 回傳期間跨午夜，沿用原查詢結果、不在回傳後重查；下一個請求才依新日期重算。
5. 每日額度用盡維持 HTTP 200 `status=quota_exhausted`；其餘一律回 200，用 `status` 區分。

## 回應契約

- 成功／其他狀態的 `status` 為 `results`／`quota_exhausted`／`unconfigured`／`no_results`／`error`；非 `results` 附可讀 `message`（`error` 另附 `error_message`）。
- `results` 的 `offers` 最多 25 筆（依總價排序取最便宜；無個人回傳筆數設定，維持 25 筆），欄位含 `origin`／`destination`／`departure_date`／`return_date`／`airline`／`airline_code`／`airline_tag`／`departure_time`／`arrival_time`／`duration_minutes`／`return_departure_time`／`return_arrival_time`／`return_duration_minutes`／`total_price_twd`／`stops`／`booking_url`／`source`／`queried_at`。`return_departure_time`／`return_arrival_time`（`"HH:MM:SS"` 或 `null`）與 `return_duration_minutes`（正整數或 `null`）為 additive 欄位且固定存在；來源有回傳回程 leg（Skyscanner）時有值，無回程時間（Google Flights／缺資料）時為 `null`；既有 `departure_time`／`arrival_time` 維持 `HH:MM:SS`。`/explore-flights-price` 沒有個人設定，使用系統預設來源 **Skyscanner**，因此 `source` 為 `Skyscanner`、`booking_url` 為 Skyscanner 搜尋頁；未在設定頁改選 Google Flights 的個人查詢／LINE／Telegram 也同樣使用 Skyscanner（同條件可共用當日快取），明確選 Google Flights 的使用者才走 Google Flights。`stops` 為 additive 整數欄位，表示實際去程轉機次數：`0`＝直飛、`1`＝轉機一次、`2`＝轉機兩次，不限航班時可為 `3` 以上；`airline_tag` 為 additive 字串欄位；既有欄位型別與狀態碼不變。`/explore-flights-price` 的 `booking_url` 為 Skyscanner 搜尋 URL（`max_stops`／航空公司限制在本地過濾，URL 不編碼）；明確選 Google Flights 的個人查詢才使用 Google Flights URL。
- `airline`／`airline_code`／`airline_tag`：限制與不限模式皆以主要行銷航空為主（第一段第一個有效行銷條目），`airline_code` 為行銷代碼、`airline` 為行銷名稱（不再包含「（承攬：…）」後綴）；行程有共享段（行銷航空 A、承攬航空 B 且 B 不在該段行銷集合內）時 `airline_tag` 為 `承攬：承攬名稱`（只列共享段，依航段順序以承攬代碼去重、以「、」分隔；名稱缺時取該段→metadata→代碼），無共享段，或 raw 行銷／承攬資料不可得／malformed 而沿用最佳可得名稱時為 `""`；任何實際轉機次數的共享班號行程仍會帶完整 tag。例如 NH 行銷／長榮承攬時 `airline_code="NH"`、`airline="全日空航空"`、`airline_tag="承攬：長榮航空"`（`airlines=NH` 或 `airlines=BR` 均可查到）；LINE／Telegram 與設定頁空間不足時只影響呈現（可顯示精簡 tag「承攬」），API 一律回完整 tag。其餘欄位與狀態碼不變。
- `failed_dates` 為查價失敗的日期（ISO 字串），不在 `offers` 也不在 `failed_dates` 代表查價完成但無符合航班。
- 查詢只讀結果，不送聊天訊息；同日同條件（含 airlines 與 max_stops；不限航空與各限制清單、不同 max_stops 為不同快取鍵）快取直接回傳、不計額度也不受限流影響；HTTP 搜尋與聊天查詢、設定網頁查詢共用同一個全域短時限流與每日額度。

## 呼叫範例

```sh
HTTP_QUERY_TOKEN=<32 字元以上隨機字串>
curl -H "Authorization: Bearer <HTTP_QUERY_TOKEN>" \
  "http://127.0.0.1:8080/explore-flights-price?destination=kix&date_start=2027-02-08&date_end=2027-02-15"
# 省略 airlines 即不限航空公司；要限制時加 &airlines=CI,BR
# 省略 max_stops 即不限轉機；要限制時加 &max_stops=0（直飛）、1（最多 1 次）或 2（最多 2 次）
# 經 ngrok 對外時另加 -H "ngrok-skip-browser-warning: 1"
```

## iPhone 捷徑（Shortcuts／Siri）

新增捷徑 →「取得 URL 內容」：URL 填 `https://<你的-ngrok-domain>/explore-flights-price`（可加 query 參數，如 `destination`、`date_start`、`date_end`、`airlines`、`max_stops`；省略 `airlines` 搜尋全部航空公司，省略 `max_stops` 不限轉機），方法 `GET`，Headers 加 `Authorization: Bearer <HTTP_QUERY_TOKEN>` 與 `ngrok-skip-browser-warning: 1`；執行後用「取得字典值」取 `status`／`offers`（若回 HTTP 429 表示短時查詢次數過多，稍後再試）。一次查詢只查單一來回日期組合與一個 `max_stops` 上限（最多 1 次 provider 請求，計 1 次每日額度與限流，最多回 25 筆），可能數十秒，捷徑過長可能逾時；同日相同條件的每日推播或個人查詢會暖快取。
