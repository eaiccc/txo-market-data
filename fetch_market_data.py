#!/usr/bin/env python3
"""抓取公開的背景行情，逐日存成 App 讀取的 JSON。只用 Python 標準函式庫。

用法：python3 fetch_market_data.py --out data

- 每個來源、每個交易日一個檔：<資料夾>/<來源>/<日期>.json
- index.json 列出每個來源有哪些日期，以及這次抓取是否成功
- 內容沒有變時不改寫檔案，所以同一天重跑結果相同
- 來源只給最近一個交易日或當月。漏抓的日期不會出現，也不用其他日期填補
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1
TAIPEI = timezone(timedelta(hours=8))
TAIFEX = "https://openapi.taifex.com.tw/v1/"
TWSE = "https://openapi.twse.com.tw/v1/"

SESSIONS = {"一般": "day", "盤後": "night"}
TYPES = {"買權": "C", "賣權": "P", "CALL": "C", "PUT": "P"}
INVESTORS = {"自營商": "dealer", "投信": "trust", "外資及陸資": "foreign"}

Json = Any
Fetch = Callable[[str], Json]


class SourceError(Exception):
    """來源內容不符合預期。訊息會寫進 index.json 給使用者看。"""


@dataclass(frozen=True)
class Day:
    trading_date: date
    as_of: datetime
    payload: Json


# MARK: 解析


def number(raw: Any) -> int | float | None:
    """「-」、「--」、「NULL」與空白是沒有資料，回傳 None。看不懂的文字視為格式改變。"""
    text = str(raw).strip().replace(",", "").removesuffix("%")
    if text in ("", "-", "--", "NULL", "None"):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise SourceError(f"數字格式不明：{raw!r}") from None
    if not value.is_finite():
        raise SourceError(f"數字格式不明：{raw!r}")
    return int(value) if value == value.to_integral_value() else float(value)


def day_of(raw: str) -> date:
    try:
        # strptime 也接受少一位的日期，例如 2026122 會變成 12 月 2 日。
        if len(raw) != 8:
            raise ValueError
        return datetime.strptime(raw, "%Y%m%d").date()
    except (TypeError, ValueError):
        raise SourceError(f"日期格式不明：{raw!r}") from None


def roc_day_of(raw: str) -> date:
    """證交所的民國年日期，例如 1151224 是 2026-12-24。"""
    text = str(raw)
    if len(text) != 7 or not text.isdecimal():
        raise SourceError(f"日期格式不明：{raw!r}")
    return day_of(f"{int(text[:3]) + 1911}{text[3:]}")


def lookup(table: dict[str, str], raw: str) -> str:
    try:
        return table[raw]
    except KeyError:
        raise SourceError(f"未知的分類：{raw!r}") from None


def day_close(day: date) -> datetime:
    """一般交易時段收盤。同一天的檔案也包含前一晚開始、當天 05:00 結束的夜盤。"""
    return datetime.combine(day, time(13, 45), TAIPEI)


def group_by_day(rows: list[dict], convert: Callable[[dict], Any],
                 day: Callable[[dict], date] = lambda row: day_of(row["Date"])) -> list[Day]:
    days: dict[date, list] = {}
    for row in rows:
        days.setdefault(day(row), []).append(convert(row))
    if not days:
        raise SourceError("來源沒有任何資料")
    return [Day(day, day_close(day), converted) for day, converted in sorted(days.items())]


def as_table(columns: list[str], day: Day) -> Day:
    return Day(day.trading_date, day.as_of, {"columns": columns, "rows": day.payload})


# MARK: 來源


def options(fetch: Fetch) -> list[Day]:
    """TXO 每日行情。拿掉沒有成交、沒有結算價也沒有未平倉量的列。"""
    columns = ["series", "strike", "type", "session", "open", "high", "low", "close",
               "volume", "settlement", "open_interest", "bid", "ask"]
    raw = [r for r in fetch(TAIFEX + "DailyMarketReportOpt") if r["Contract"] == "TXO"]

    def convert(r: dict) -> list:
        return [
            r["ContractMonth(Week)"], number(r["StrikePrice"]), lookup(TYPES, r["CallPut"]),
            lookup(SESSIONS, r["TradingSession"]),
            *(number(r[k]) for k in ("Open", "High", "Low", "Close", "Volume",
                                     "SettlementPrice", "OpenInterest", "BestBid", "BestAsk")),
        ]

    days = [Day(d.trading_date, d.as_of, [r for r in d.payload if r[8] or r[9] is not None or r[10]])
            for d in group_by_day(raw, convert)]
    if not all(d.payload for d in days):
        raise SourceError("只有空白的行情")
    return [as_table(columns, d) for d in days]


def futures(fetch: Fetch) -> list[Day]:
    """台指期每日行情，不含價差委託。"""
    columns = ["series", "session", "open", "high", "low", "close", "volume",
               "settlement", "open_interest", "bid", "ask"]
    raw = [r for r in fetch(TAIFEX + "DailyMarketReportFut")
           if r["Contract"] == "TX" and "/" not in r["ContractMonth(Week)"]]

    def convert(r: dict) -> list:
        return [
            r["ContractMonth(Week)"], lookup(SESSIONS, r["TradingSession"]),
            *(number(r[k]) for k in ("Open", "High", "Low", "Last", "Volume",
                                     "SettlementPrice", "OpenInterest", "BestBid", "BestAsk")),
        ]

    return [as_table(columns, d) for d in group_by_day(raw, convert)]


def delta(fetch: Fetch) -> list[Day]:
    """期交所的 Delta 檔沒有日期，借用同一次抓到的 TXO 行情日期，並標示是推定。

    Delta 依前一交易日收盤計算，06:45 公布當天適用的值，14:30 起改放下一交易日的值，
    所以只有 14:30 以前抓到的，才對得上行情那一天。見 `run` 的檢查。
    """
    trading_day = options(fetch)[-1].trading_date
    rows = [
        [r["ContractMonth(Week)"], number(r["StrikePrice"]), lookup(TYPES, r["CallPut"]), number(r["Delta"])]
        for r in fetch(TAIFEX + "DailyOptionsDelta") if r["Contract"] == "TXO"
    ]
    if not rows:
        raise SourceError("來源沒有任何資料")
    return [Day(trading_day, day_close(trading_day),
                {"date_inferred": True, "columns": ["series", "strike", "type", "delta"], "rows": rows})]


def put_call_ratio(fetch: Fetch) -> list[Day]:
    days = group_by_day(fetch(TAIFEX + "PutCallRatio"), lambda r: {
        "put_volume": number(r["PutVolume"]), "call_volume": number(r["CallVolume"]),
        "volume_ratio": number(r["PutCallVolumeRatio%"]),
        "put_open_interest": number(r["PutOI"]), "call_open_interest": number(r["CallOI"]),
        "open_interest_ratio": number(r["PutCallOIRatio%"]),
    })
    return [Day(d.trading_date, d.as_of, d.payload[0]) for d in days]


def institutional(fetch: Fetch) -> list[Day]:
    """三大法人的台指期與 TXO 買賣權部位，單位是口。"""
    base = TAIFEX + "MarketDataOfMajorInstitutionalTradersDetailsOf"
    futures = [r for r in fetch(base + "FuturesContractsBytheDate") if r["ContractCode"] == "臺股期貨"]
    options = [r for r in fetch(base + "CallsAndPutsBytheDate") if r["ContractCode"] == "臺指選擇權"]
    raw = [(r, "TX") for r in futures] + [(r, "TXO_" + lookup(TYPES, r["CallPut"])) for r in options]
    columns = ["product", "investor", "traded_net", "open_interest_long",
               "open_interest_short", "open_interest_net"]

    def convert(r: dict, product: str) -> list:
        return [product, lookup(INVESTORS, r["Item"]), number(r["TradingVolume(Net)"]),
                number(r["OpenInterest(Long)"]), number(r["OpenInterest(Short)"]),
                number(r["OpenInterest(Net)"])]

    days = group_by_day([r | {"product": product} for r, product in raw], lambda r: convert(r, r["product"]))
    # 期貨與選擇權是兩個檔，更新時間不同時會各缺一半，不能拿來蓋掉完整的資料。
    complete = {(p, i) for p in ("TX", "TXO_C", "TXO_P") for i in INVESTORS.values()}
    for d in days:
        if len(d.payload) != len(complete) or {(r[0], r[1]) for r in d.payload} != complete:
            raise SourceError(f"{d.trading_date} 的期貨與選擇權資料不齊全")
    return [as_table(columns, d) for d in days]


def fx(fetch: Fetch) -> list[Day]:
    days = group_by_day(fetch(TAIFEX + "DailyForeignExchangeRates"), lambda r: {
        "USD/TWD": number(r["USD/NTD"]), "USD/JPY": number(r["USD/JPY"]), "USD/CNY": number(r["USD/RMB"]),
    })
    return [Day(d.trading_date, d.as_of, d.payload[0]) for d in days]


def taiex(fetch: Fetch) -> list[Day]:
    """加權指數開高低收與集中市場成交值（元）。來源只給當月。"""
    def by_day(path: str) -> dict[date, dict]:
        return {roc_day_of(r["Date"]): r for r in fetch(TWSE + path)}

    prices, trades = by_day("indicesReport/MI_5MINS_HIST"), by_day("exchangeReport/FMTQIK")
    if not prices:
        raise SourceError("來源沒有任何資料")
    # 指數與成交值是兩個檔，更新時間不同時不能只存一半。
    if prices.keys() != trades.keys():
        raise SourceError("指數與成交值的日期不一致")
    days = []
    for day, r in sorted(prices.items()):
        close = number(r["ClosingIndex"])
        if close is None or close != number(trades[day]["TAIEX"]):
            raise SourceError(f"{day} 的收盤指數不一致")
        days.append(Day(day, day_close(day), {
            "open": number(r["OpeningIndex"]), "high": number(r["HighestIndex"]),
            "low": number(r["LowestIndex"]), "close": close,
            "change": number(trades[day]["Change"]), "turnover": number(trades[day]["TradeValue"]),
        }))
    return days


def sector_indices(fetch: Fetch) -> list[Day]:
    """類股指數，以及不含電子或金融的加權指數。不含報酬、槓桿與反向指數。"""
    raw = [r for r in fetch(TWSE + "exchangeReport/MI_INDEX")
           if r["指數"].endswith("類指數") or r["指數"].startswith("未含") and "報酬" not in r["指數"]]

    def convert(r: dict) -> list:
        change = number(r["漲跌點數"])
        if change:  # 來源把正負號放在另一欄，平盤時不一定有
            change *= {"+": 1, "-": -1}[lookup({"+": "+", "-": "-"}, r["漲跌"])]
        return [r["指數"], number(r["收盤指數"]), change]

    days = group_by_day(raw, convert, lambda r: roc_day_of(r["日期"]))
    for d in days:
        closes = {name: close for name, close, _ in d.payload}
        missing = [n for n in ("電子工業類指數", "半導體類指數", "金融保險類指數") if closes.get(n) is None]
        if missing:
            raise SourceError(f"{d.trading_date} 少了{'、'.join(missing)}")
    return [as_table(["index", "close", "change"], d) for d in days]


def large_traders(fetch: Fetch) -> list[Day]:
    """台指期前五大與前十大交易人的未平倉量，單位是口，小台已折算成大台。

    `all` 是全部交易人，`specific` 是其中的特定法人。`series` 除了月份，還有
    `weekly`（所有週契約）與 `all`（所有契約）。
    """
    columns = ["series", "traders", "top5_long", "top5_short", "top10_long", "top10_short", "open_interest"]
    # 所有契約在期交所網站的代碼是 999999，在 OpenAPI 是 999912。
    series = {"666666": "weekly", "999912": "all", "999999": "all"}
    raw = [r for r in fetch(TAIFEX + "OpenInterestOfLargeTradersFutures") if r["Contract"] == "TX"]

    def convert(r: dict) -> list:
        return [
            series.get(r["SettlementMonth"], r["SettlementMonth"]),
            lookup({"0": "all", "1": "specific"}, r["TypeOfTraders"]),
            *(number(r[k]) for k in ("Top5Buy", "Top5Sell", "Top10Buy", "Top10Sell", "OIOfMarket")),
        ]

    days = group_by_day(raw, convert)
    for d in days:
        if not {("all", "all"), ("all", "specific")} <= {(r[0], r[1]) for r in d.payload}:
            raise SourceError(f"{d.trading_date} 少了所有契約的合計")
    return [as_table(columns, d) for d in days]


SOURCES: dict[str, Callable[[Fetch], list[Day]]] = {
    "options": options,
    "futures": futures,
    "delta": delta,
    "put_call_ratio": put_call_ratio,
    "institutional": institutional,
    "fx": fx,
    "taiex": taiex,
    "sector_indices": sector_indices,
    "large_traders": large_traders,
}


# MARK: 下載與存檔


def download(url: str) -> Json:
    request = urllib.request.Request(url, headers={"User-Agent": "txo-market-data", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def cached(fetch: Fetch) -> Fetch:
    """同一次執行中，同一個網址只下載一次。失敗也只試一次。"""
    results: dict[str, Json | Exception] = {}

    def get(url: str) -> Json:
        if url not in results:
            try:
                results[url] = fetch(url)
            except Exception as error:  # noqa: BLE001 - 由各來源回報
                results[url] = error
        result = results[url]
        if isinstance(result, Exception):
            raise result
        return result

    return get


def read_json(path: Path) -> Json | None:
    return json.loads(path.read_text("utf-8")) if path.exists() else None


def write_json(path: Path, content: Json) -> None:
    """先寫暫存檔再換名，中斷時不會留下寫到一半的檔案。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(content, file, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            file.write("\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def without_time(content: Json | None) -> Json | None:
    return {k: v for k, v in content.items() if k != "generated_at"} if content else None


def write_if_changed(path: Path, content: Json, now: datetime) -> bool:
    if without_time(read_json(path)) == json.loads(json.dumps(content)):
        return False
    write_json(path, content | {"generated_at": now.isoformat(timespec="seconds")})
    return True


def matches_quotes(path: Path, now: datetime) -> bool:
    """Delta 能不能存成這一天。

    下午起來源放的是下一交易日的值。之前就存好的日期也不改寫，因為行情還沒更新時，
    來源可能已經換成新的 Delta。
    """
    if now.time() >= time(14, 0):
        return False
    old = read_json(path)
    return old is None or datetime.fromisoformat(old["generated_at"]).astimezone(TAIPEI).date() == now.date()


def published_days(folder: Path) -> tuple[dict[str, str], list[str]]:
    """已存的日期與產生時間，以及壞掉的檔案。一個壞檔不影響其他日期。"""
    days, broken = {}, []
    for path in sorted(folder.glob("*.json")):
        try:
            days[path.stem] = read_json(path)["generated_at"]
        except (ValueError, KeyError, TypeError):
            broken.append(path.name)
    return days, broken


def reason(error: Exception) -> str:
    if isinstance(error, SourceError):
        return str(error)
    if isinstance(error, KeyError):
        return f"來源少了欄位 {error}"
    return f"{type(error).__name__}: {error}"


def run(out: Path, fetch: Fetch = download, now: datetime | None = None) -> dict[str, str | None]:
    """回傳每個來源的失敗原因，成功是 None。"""
    now = (now or datetime.now(TAIPEI)).astimezone(TAIPEI)
    fetch = cached(fetch)
    failures: dict[str, str | None] = {}
    for name, load in SOURCES.items():
        try:
            for day in load(fetch):
                path = out / name / f"{day.trading_date}.json"
                if name == "delta" and not matches_quotes(path, now):
                    continue
                write_if_changed(path, {
                    "format_version": FORMAT_VERSION, "source": name,
                    "trading_date": str(day.trading_date), "as_of": day.as_of.isoformat(),
                    "payload": day.payload,
                }, now)
            failures[name] = None
        except Exception as error:  # noqa: BLE001 - 一個來源失敗不影響其他來源
            failures[name] = reason(error)

    sources = {}
    for name in SOURCES:
        days, broken = published_days(out / name)
        if broken:
            failures[name] = failures[name] or f"檔案損壞：{'、'.join(broken)}"
        sources[name] = {"days": days, "latest": max(days, default=None), "error": failures[name]}
    write_if_changed(out / "index.json", {"format_version": FORMAT_VERSION, "sources": sources}, now)
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取公開的背景行情")
    parser.add_argument("--out", type=Path, required=True, help="輸出資料夾，會逐日累積")
    out = parser.parse_args().out
    failures = run(out)
    index = read_json(out / "index.json")
    for name, error in failures.items():
        latest = index["sources"][name]["latest"] or "沒有資料"
        print(f"{'失敗' if error else '完成'}  {name:<15} 最新 {latest}" + (f"  {error}" if error else ""))
    return 1 if any(failures.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
