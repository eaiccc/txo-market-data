# TXO 公開行情

台指選擇權每日背景行情，逐日存成 JSON。內容只有交易所公開的市場資料，不含任何個人或交易紀錄。

## 資料

`data/index.json` 列出每個來源有哪些日期，以及最近一次抓取是否成功。每個來源、每個交易日一個檔：`data/<來源>/<日期>.json`。

| 來源 | 內容 | 出處（數字為政府資料開放平臺編號） |
| --- | --- | --- |
| `options` | 臺指選擇權每日行情 | [11320](https://data.gov.tw/dataset/11320) |
| `futures` | 臺股期貨每日行情 | [11319](https://data.gov.tw/dataset/11319) |
| `delta` | 選擇權每日 Delta | [11321](https://data.gov.tw/dataset/11321) |
| `put_call_ratio` | 臺指選擇權 Put/Call 比 | [11322](https://data.gov.tw/dataset/11322) |
| `institutional` | 三大法人部位 | [11596](https://data.gov.tw/dataset/11596)、[11600](https://data.gov.tw/dataset/11600) |
| `fx` | 每日外幣參考匯率 | [11339](https://data.gov.tw/dataset/11339) |
| `taiex` | 加權指數開高低收、漲跌與成交值（元） | [證交所 OpenAPI](https://openapi.twse.com.tw/) `MI_5MINS_HIST`、`FMTQIK` |
| `sector_indices` | 類股指數收盤與漲跌 | 證交所 OpenAPI `MI_INDEX` |
| `large_traders` | 台指期大額交易人未平倉量 | 期交所 OpenAPI `OpenInterestOfLargeTradersFutures` |

- 已篩選與換格式：只留臺指相關商品，`"-"` 轉為 `null`，拿掉沒有成交、結算價與未平倉量的選擇權。
- 來源只提供最近一個交易日或當月。漏抓的日期留空，不用其他日期填補。
- Delta 的來源沒有日期欄，借用同一次抓到的選擇權行情日期，並標示 `date_inferred`。

## 更新

每天台北時間清晨自動更新（04:43 到 07:43 共 5 次）。也可以到 Actions 頁手動執行「更新行情」，或在本機執行（Python 3.10 以上，不用安裝套件）：

```bash
python3 fetch_market_data.py --out data
```

測試（不連網路）：

```bash
python3 -m unittest discover -s tests
```

## 資料出處

臺灣期貨交易所與臺灣證券交易所，2026 年，上表所列資料集。經 [期交所 OpenAPI](https://openapi.taifex.com.tw/) 與[證交所 OpenAPI](https://openapi.twse.com.tw/) 取得，依[政府資料開放授權條款第 1 版](https://data.gov.tw/license)釋出與利用。本 repo 與期交所、證交所無關，資料僅供參考，不保證正確或即時，也不構成投資建議。
