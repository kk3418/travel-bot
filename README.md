# 低價機票提醒 LINE Bot

## 這個 bot 在做什麼

- 只搜尋 **一條來回航線**，航線、出發日期區間、來回天數與航空公司 allowlist 都放在 `config.json`。
- 每天早上 09:00（台北時間）針對區間內每個出發日，用 fast-flights 查一次 Google Flights 來回票價；把每個出發日最便宜的一筆，依總價取前 8 天推播到 LINE。
- 目前的範例設定：`TPE → FUK`、出發日 `2027-02-08`～`2027-02-22`、`trip_days=6`（6 天 5 夜，回程＝出發日＋5）、航空公司 `CI/BR/JL/CX/JX/IT`。
- 在 LINE 傳「立即查詢」可隨時重跑一輪，內容與當天排程推播完全相同；每天最多 3 次。
- 只找直飛（`max_stops=0`）；早於今天的出發日會自動跳過；日期區間最多 31 天。

## LINE 會收到什麼

- 一份橫向滑動訊息（carousel），依總價由低到高排列，最多 8 天。
- 每頁含航線與航空公司、去程日期／起飛與抵達時間、回程日期、來回總價（TWD）、資料來源、查詢時間，以及「查看 Google Flights」按鈕。
- 價格是 Google Flights 顯示的**來回總價（含稅／費）**；fast-flights 不提供回程航班明細，回程只顯示查詢用的日期，實際明細與開票以 Google Flights 為準。
- 沒有符合條件的機票時：排程不推播；「立即查詢」回覆「今日無符合條件的推播內容。」
- 部分日期查價失敗時，推播成功結果並在 carousel 尾端加一頁「⚠️ 部分日期查價失敗」；全部失敗時排程不推播，「立即查詢」回覆「查詢暫時無法完成，請稍後再試。」。
- 「立即查詢」每天最多 3 次，超過回覆「查價額度已用盡，請明天再試。」。
- 排程若在推播途中被服務關閉中斷，下次啟動可能再補送一次同一批（at-least-once）。「立即查詢」若 LINE reply 失敗會改用 push；若 LINE 已收到但回應遺失，可能重複一次。兩者都是外部 API 無 idempotency key 的限制。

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
  "state_file": "data/travelbot.sqlite3"
}
```

- `origin`／`destination`：IATA 機場 3 碼，需不同。
- `date_start`／`date_end`：出發日區間，含頭尾，最多 31 天。
- `trip_days`：包含出發日的總天數，`6`＝6 天 5 夜；回程＝出發日＋(`trip_days` - 1)。
- `airlines`：IATA 航空公司 2 碼 allowlist；只會顯示清單內的可見航空公司。allowlist 是上限，不保證每條航線都有這些航空公司的直飛；例如 TPE→FUK 直飛目前可能只有部分航空公司。
- 舊的 `destinations_file`／`origin_airports`／`default_trip_days`／`exchange_rates_to_twd` 等 key 不再支援，留著會啟動失敗。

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

fast-flights 的真實網路呼叫不在 unit test 內；需要時另外做 live smoke test。Google Flights 可能以驗證頁限流，這是外部來源風險，不是程式錯誤。
