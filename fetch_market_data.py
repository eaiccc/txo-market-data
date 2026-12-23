#!/usr/bin/env python3
"""抓取公開的背景行情，逐日存成 App 讀取的 JSON。只用 Python 標準函式庫。

用法：python3 fetch_market_data.py --out data

- 每個來源、每個交易日一個檔：<資料夾>/<來源>/<日期>.json
- index.json 列出每個來源有哪些日期，以及這次抓取是否成功
- 內容沒有變時不改寫檔案，所以同一天重跑結果相同
- 來源只給最近一個交易日。漏抓的日期不會出現，也不用其他日期填補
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
    """「-」、「NULL」與空白是沒有資料，回傳 None。看不懂的文字視為格式改變。"""
    text = str(raw).strip().replace(",", "").removesuffix("%")
    if text in ("", "-", "NULL", "None"):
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
        return datetime.strptime(raw, "%Y%m%d").date()
    except (TypeError, ValueError):
        raise SourceError(f"日期格式不明：{raw!r}") from None


def lookup(table: dict[str, str], raw: str) -> str:
    try:
        return table[raw]
    except KeyError:
        raise SourceError(f"未知的分類：{raw!r}") from None


def day_close(day: date) -> datetime:
    """一般交易時段收盤。同一天的檔案也包含前一晚開始、當天 05:00 結束的夜盤。"""
    return datetime.combine(day, time(13, 45), TAIPEI)


def group_by_day(rows: list[dict], convert: Callable[[dict], Any]) -> list[Day]:
    days: dict[date, list] = {}
    for row in rows:
        days.setdefault(day_of(row["Date"]), []).append(convert(row))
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

    return [
        as_table(columns, Day(d.trading_date, d.as_of,
                              [r for r in d.payload if r[8] or r[9] is not None or r[10]]))
        for d in group_by_day(raw, convert)
    ]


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
    """期交所的 Delta 檔沒有日期，借用同一次抓到的 TXO 行情日期，並標示是推定。"""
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
    raw = [r for r in fetch(base + "FuturesContractsBytheDate") if r["ContractCode"] == "臺股期貨"]
    raw += [r for r in fetch(base + "CallsAndPutsBytheDate") if r["ContractCode"] == "臺指選擇權"]
    columns = ["product", "investor", "traded_net", "open_interest_long",
               "open_interest_short", "open_interest_net"]

    def convert(r: dict) -> list:
        product = "TXO_" + lookup(TYPES, r["CallPut"]) if "CallPut" in r else "TX"
        return [product, lookup(INVESTORS, r["Item"]), number(r["TradingVolume(Net)"]),
                number(r["OpenInterest(Long)"]), number(r["OpenInterest(Short)"]),
                number(r["OpenInterest(Net)"])]

    return [as_table(columns, d) for d in group_by_day(raw, convert)]


def fx(fetch: Fetch) -> list[Day]:
    days = group_by_day(fetch(TAIFEX + "DailyForeignExchangeRates"), lambda r: {
        "USD/TWD": number(r["USD/NTD"]), "USD/JPY": number(r["USD/JPY"]), "USD/CNY": number(r["USD/RMB"]),
    })
    return [Day(d.trading_date, d.as_of, d.payload[0]) for d in days]


SOURCES: dict[str, Callable[[Fetch], list[Day]]] = {
    "options": options,
    "futures": futures,
    "delta": delta,
    "put_call_ratio": put_call_ratio,
    "institutional": institutional,
    "fx": fx,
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


def reason(error: Exception) -> str:
    if isinstance(error, SourceError):
        return str(error)
    if isinstance(error, KeyError):
        return f"來源少了欄位 {error}"
    return f"{type(error).__name__}: {error}"


def run(out: Path, fetch: Fetch = download, now: datetime | None = None) -> dict[str, str | None]:
    """回傳每個來源的失敗原因，成功是 None。"""
    now = now or datetime.now(TAIPEI)
    fetch = cached(fetch)
    failures: dict[str, str | None] = {}
    for name, load in SOURCES.items():
        try:
            for day in load(fetch):
                write_if_changed(out / name / f"{day.trading_date}.json", {
                    "format_version": FORMAT_VERSION, "source": name,
                    "trading_date": str(day.trading_date), "as_of": day.as_of.isoformat(),
                    "payload": day.payload,
                }, now)
            failures[name] = None
        except Exception as error:  # noqa: BLE001 - 一個來源失敗不影響其他來源
            failures[name] = reason(error)

    sources = {}
    for name in SOURCES:
        days = {path.stem: read_json(path)["generated_at"] for path in sorted((out / name).glob("*.json"))}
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
