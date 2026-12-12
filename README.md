# 低價機票提醒 LINE Bot

提供個人設定、目的地清單、LINE webhook／回覆與推播、每日排程、價格指標／匯率／去重邏輯，以及台灣虎航日本航線的每日價格來源。

> **目前顯示的是「每日價格指標」，不是完整航班報價。** 來源只提供單方向、單日金額；系統不把金額描述為含稅、可售或保留機位的來回總價，也不捏造航班號、起降時間、稅費或庫存。第一版只使用已驗證的 `daily-prices` API，未實作公開頁爬蟲備援。

## 需求與來源限制

- 設定檔位於 `config.json`；目的地與機場代碼位於 `data/destinations.json`。
- 查詢範圍涵蓋 `data/destinations.json` 內所有日本地點（東京 NRT/HND、大阪 KIX、福岡 FUK、沖繩 OKA），不受 monitors 啟用狀態限縮：有啟用 monitor 的地點沿用其旅遊天數與日期範圍，沒有的使用 `default_trip_days` 與「明日起 90 天」。
- 虎航來源只查已查證的直飛航線：TPE-NRT、TPE-HND、TPE-KIX、TPE-FUK、TPE-OKA。TSA 出發與非日本目的地不呼叫虎航，也不產生訊息（虎航本就不提供該航線）。
- 來源為官網前端公開使用的 `https://api-cms.tigerairtw.com/api/app/book/daily-prices`。只在低頻、固定額度、不繞過登入、驗證碼、反爬或速率限制時呼叫；官方明確禁止或阻擋時停止，不採取對抗手段。
- 排程預設為台北時間每日 09:00；未指定日期搜尋明日起 90 天（含起訖日），回程為出發日加旅遊天數。服務須保持執行且主機醒著／連網；若當天錯過排程，啟動／喚醒後補跑一次，不逐日回補。
- 外幣匯率由設定檔維護，需有 `as_of` 日期；超過 30 天視為過期，換算至 TWD 元採四捨五入。
- 測試可使用 fixture，但只限 isolated test harness；測試一律使用 mock LINE transport，不會把測試價格送到真實 LINE。真實 TPE 去回資料仍需以實際查詢驗證。
- 不探測未公開／內部 API，不繞過登入、驗證碼、反爬機制或速率限制。robots.txt 不是抓取授權。

## 每日價格與預算語義

- 每條 TPE 日本航線各查一次去程與一次回程，五條航線共 10 個 API requests；每次立即查詢與每日排程都涵蓋全部日本地點。相同航線與日期範圍的 requests 會共用快取，避免重複呼叫。
- 只將 `return_date = departure_date + trip_days` 的去回日價配成一組；不會把不同日期的最低去程與回程任意相加。
- 去程與回程金額各自換算、四捨五入至 TWD，再相加為「每日價格參考合計」。查詢結果不再套用預算上限過濾：每個地點回報範圍內參考合計最低的一組；config 的 `max_price_twd` 欄位保留但不再影響查詢輸出。
- 日價為 0、缺值、無效，或任一方向缺少／過期匯率時，該日期組合不成立；不會視為免費或猜測匯率。
- 每個**地區**一份橫向滑動（carousel）訊息：有結果的地區，其各地點最低價各成一頁（東京 NRT/HND 一起比價），頁面按參考合計由低到高排列；部分航線查價失敗在同一份內以狀態頁加註。查無結果或全部航線失敗的地點仍回一則文字狀態訊息。單份滑動訊息一排不超過 8 頁，超過時拆成多份、不丟失不重複；多個地區時各地區各一份，按各份最低價送出。TSA 出發與非日本目的地不產生訊息。
- 通知分別列出去程、回程金額與參考合計，並明示「每日價格指標，未確認含稅與可售總價」。訂票連結帶入相同航線、去回日期、1 位成人、`roundTrip` 與 TWD。
- 排程與立即查詢套用相同的每地點輸出規則；排程只在新航線日期組合或更低的 TWD 參考合計時通知該地點的最低價，非最低價的新組合不再通知。立即查詢仍回報本次結果，成功送達後更新歷史，供後續排程去重。
- 送出前會檢查單次訊息總數是否超過 10 則（僅記錄，尚未定義超限時的處置）。
- 某航線失敗或額度用盡時，不會抹掉其他地點的成功結果；只有全部適用航線都成功且皆無結果，才回覆各地點「查無符合條件的機票」。

## 上游額度

所有虎航 API requests 串行、並發 1，且不做自動 retry：

| 限制 | 上限 |
| --- | --- |
| 每次立即查詢 | 10 requests |
| 手動立即查詢 | 每個 Asia/Taipei 本地日 3 次 |
| 每日排程 | 10 requests |
| 每日上游總量 | 40 requests |

- 失敗、timeout 或 HTTP 錯誤的已發出請求也計數；單次搜尋內的 cache hit 不計數。
- 第 4 次手動查詢會在任何上游呼叫前停止。額度不足的航線回報額度狀態，不會產生半組去回結果或誤報查無機票。
- 額度與手動次數存於 SQLite，重啟不歸零；atomic reservation 與共享 async lock 避免排程／webhook 競態超額。
- 只支援單一 Python process／Uvicorn worker。共享搜尋鎖涵蓋同 process 內不同 app／provider 實例；不可啟動多 workers 或多個服務實例共用同一上游額度。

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

預設只監聽 `127.0.0.1:8080`。健康檢查：`http://127.0.0.1:8080/health`。

## LINE 設定

1. 在 LINE Developers 建立 Messaging API channel，將 channel secret 與 channel access token 填入 `.env`。
2. 設定 `LINE_ALLOWED_USER_ID`，只允許該使用者下「立即查詢」指令；`LINE_USER_ID` 是每日提醒的推播收件者。
3. webhook URL 使用 `https://<你的網域>/webhook`。LINE 要求公開 HTTPS 入口；本機服務需搭配安全的 HTTPS tunnel／reverse proxy，單靠 localhost 無法接收 webhook。
4. 簽章會以原始 request body bytes 做 HMAC-SHA256 驗證；無 channel secret 或簽章不符時不處理 webhook。

傳送 `立即查詢 5` 可指定旅遊天數；不帶天數時使用 `default_trip_days`。查詢涵蓋全部日本地點，結果以地區為單位組成橫向滑動訊息（每地點最低價一頁、按參考合計由低到高），查無與狀態回文字訊息；LINE 每個 API request 最多 5 則：查詢若 40 秒內完成，先用 reply 傳第一批、其餘用 push；逾時則先 reply「查詢中」，完成後以 push 分批送出。reply token 每次只用一次。失敗批次停止後續傳送，不立即重試；已成功送達的批次才更新去重，未送結果留待之後的排程重試。

若訂票連結超過 LINE uri action 的 10,000 字上限，系統不會截斷或標記已通知；立即查詢會提示略過，排程只記錄略過原因，其餘可送結果仍會傳送。組訊息時即依 carousel JSON 的 50 KB 上限拆份（單頁仍放不下才略過），避免送出時整批失敗；送出前仍檢查 altText（1,500 字）與 50 KB 上限，超限不送、不截斷。

## 設定

每個 `monitors` 項目包含目的地、每日價格參考合計上限、旅遊天數、日期範圍與啟用狀態。複製 `config.example.json` 的 monitor 範例即可新增項目；`date_range` 可設為 `null`，或設為：

```json
"date_range": { "start": "2027-03-01", "end": "2027-03-31" }
```

啟用的 monitor 決定該地點的旅遊天數與日期範圍；停用或缺少 monitor 的日本地點仍會被查詢，改用 `default_trip_days` 與「明日起 90 天」。`max_price_twd` 欄位保留但目前不影響查詢輸出（結果為每地點最低價）。

外幣匯率格式：

```json
"JPY": { "twd_per_unit": "0.22", "as_of": "2026-12-09" }
```

範例匯率僅供格式說明，請自行維護可信且未過期的匯率。缺少／過期匯率時，該日期組合不成立（無法換算至 TWD），不會視為免費或猜測匯率。

## 查價來源介面

Provider 以整批 `SearchRequest` 搜尋，並對每個 `monitor_id＋origin＋destination` 回報 `ok`、`error`、`unsupported` 或 `quota_exhausted`。成功結果使用獨立的每日價格模型，不沿用需要含稅總價或航班欄位的 `FlightOffer` 語義。

`daily-prices` parser 只讀取 `data[]` 的 `origin`、`destination`、`date`、`currency`、`amount`；`amountDiff` 與 `fareLabels` 不用來推論可售性。回應航線不符、矛盾重複資料或 envelope 異常會 fail closed。

排程保留全域每日 idempotency，並在 SQLite 記錄每條航線明細。正式 app 預設組裝虎航 provider，測試仍可注入 fake provider；HTTP client 在 app lifespan 結束時關閉。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q travelbot tests
.venv/bin/python -m pip check
```

測試 fixture 與 mock LINE transport 不會被正式服務載入。單元測試通過不代表已完成真實 TPE-KIX 去回查詢或真實 LINE channel 驗證。
