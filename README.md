# 低價機票提醒 LINE Bot

目前是**來源無關的首階段**：提供個人設定、目的地清單、LINE webhook／回覆與推播流程、每日排程控制、機票條件／匯率／去重邏輯，以及查價 provider 介面。

> **目前尚未接上任何即時機票來源。** 服務不會產生、模擬或推播假票價。LINE「立即查詢」會回覆「目前尚未設定可用查價來源，無法查詢機票」；每日排程只記錄來源未設定，不發送票價通知。即時查價與真實票價提醒需等取得符合需求的授權來源及憑證後再接通。

## 需求與來源限制

- 設定檔位於 `config.json`；目的地與機場代碼位於 `data/destinations.json`。
- 初始目的地：東京 NRT/HND、大阪 KIX、福岡 FUK、沖繩 OKA、釜山 PUS、曼谷 BKK/DMK、清邁 CNX、上海 PVG/SHA、深圳 SZX、重慶 CKG、香港 HKG。
- 排程預設為台北時間每日 09:00；未指定日期搜尋明日起 90 天（含起訖日），回程為出發日加旅遊天數。服務須保持執行且主機醒著／連網；若當天錯過排程，啟動／喚醒後補跑一次，不逐日回補。
- 外幣匯率由設定檔維護，需有 `as_of` 日期；超過 30 天視為過期，換算至 TWD 元採四捨五入。
- 首階段測試可使用 fixture，但只限 isolated test harness；測試一律使用 mock LINE transport，不會把測試票價送到真實 LINE。
- 後續查價來源優先採航空公司官方 API／核准合作介面；也允許獲授權彙整商的訂票連結，但需帶入相同行程、日期及一位成人並清楚標示提供者。未確認條款前不會呼叫來源。
- 不會探測未公開／內部 API、繞過登入、驗證碼、反爬機制或速率限制。robots.txt 不是抓取授權；只有網站條款明確允許的公開資料才考慮低頻抓取。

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

傳送 `立即查詢 5` 可指定旅遊天數；不帶天數時使用 `default_trip_days`。每筆航班各以一則訊息呈現，LINE 每個 API request 最多 5 則：查詢若 40 秒內完成，先用 reply 傳第一批、其餘用 push；逾時則先 reply「查詢中」，完成後以 push 分批送出。reply token 每次只用一次。失敗批次停止後續傳送，不立即重試；已成功送達的批次才更新去重，未送結果留待之後的排程重試。

若單筆完整航班訊息（含訂票連結）超過 LINE 的 UTF-16 訊息長度上限，系統不會截斷或標記已通知；立即查詢會提示略過，排程只記錄略過原因，其餘可送結果仍會傳送。

## 設定

每個 `monitors` 項目包含目的地、含稅總價上限、旅遊天數、日期範圍與啟用狀態。複製 `config.example.json` 的 monitor 範例即可新增項目；`date_range` 可設為 `null`，或設為：

```json
"date_range": { "start": "2027-03-01", "end": "2027-03-31" }
```

外幣匯率格式：

```json
"JPY": { "twd_per_unit": "0.22", "as_of": "2026-12-09" }
```

範例匯率僅供格式說明，請自行維護可信且未過期的匯率。缺少／過期匯率時，該外幣結果不會通過預算篩選。

## 查價來源介面

首階段只定義 provider interface，未實作來源 connector。之後新增的 provider 必須明確獲授權每日自動查詢，並回傳可驗證的直飛來回票價、含稅總價／幣別、查詢時間與帶入同一組行程日期及一位成人的航空公司或授權彙整商訂票連結。來源不可用時要回報來源錯誤，不能當成「查無符合條件的機票」。

## 測試

```sh
.venv/bin/python -m unittest discover -s tests -v
```

測試 fixture 與 mock LINE transport 不會被正式服務載入。測試通過不代表已連接真實機票來源或已驗證真實 LINE channel。
