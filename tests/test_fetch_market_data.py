"""以固定樣本測試，不連網路。執行：python3 -m unittest discover -s tests"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
import fetch_market_data as market  # noqa: E402

NOW = datetime(2026, 12, 23, 7, 37, tzinfo=market.TAIPEI)


class FakeWeb:
    def __init__(self):
        self.broken = set()
        self.edits = {}

    def __call__(self, url):
        name = url.rsplit("/", 1)[-1]
        if any(part in url for part in self.broken):
            raise OSError("連線逾時")
        rows = json.loads((HERE / "fixtures" / f"{name}.json").read_text("utf-8"))
        return self.edits.get(name, lambda r: r)(rows)


class FetchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.web = FakeWeb()

    def run_once(self, now=NOW):
        return market.run(self.out, self.web, now)

    def load(self, path):
        return json.loads((self.out / path).read_text("utf-8"))

    def snapshot(self):
        return {str(p.relative_to(self.out)): p.read_bytes() for p in self.out.rglob("*") if p.is_file()}

    def test_all_sources_succeed(self):
        self.assertEqual(set(self.run_once().values()), {None})
        index = self.load("index.json")
        self.assertEqual(index["format_version"], 1)
        self.assertEqual(index["sources"]["options"]["latest"], "2026-12-22")
        self.assertEqual(set(index["sources"]), set(market.SOURCES))

    def test_rerun_gives_identical_files(self):
        self.run_once()
        before = self.snapshot()
        self.run_once(NOW + timedelta(hours=3))
        self.assertEqual(self.snapshot(), before)

    def test_dash_becomes_null_and_sessions_are_separate(self):
        self.run_once()
        table = self.load("options/2026-12-22.json")["payload"]
        rows = [dict(zip(table["columns"], r, strict=True)) for r in table["rows"]]
        self.assertTrue(all(r["series"] == "202612F4" for r in rows))
        call = {r["session"]: r for r in rows if r["strike"] == 38700 and r["type"] == "C"}
        self.assertEqual((call["day"]["close"], call["day"]["settlement"], call["day"]["open_interest"]),
                         (635, 635, 16))
        self.assertIsNone(call["night"]["settlement"])
        self.assertIsNone(call["night"]["ask"])
        self.assertEqual(call["night"]["bid"], 3.1)

    def test_futures_keep_only_outright_months(self):
        self.run_once()
        rows = self.load("futures/2026-12-22.json")["payload"]["rows"]
        self.assertEqual([(r[0], r[1], r[5]) for r in rows], [("202701", "day", 38952), ("202701", "night", 39880)])

    def test_one_failure_keeps_the_others(self):
        self.web.broken = {"PutCallRatio"}
        failures = self.run_once()
        self.assertIn("連線逾時", failures.pop("put_call_ratio"))
        self.assertEqual(set(failures.values()), {None})
        source = self.load("index.json")["sources"]["put_call_ratio"]
        self.assertIsNone(source["latest"])
        self.assertIn("連線逾時", source["error"])

    def test_failure_keeps_earlier_days(self):
        self.run_once()
        self.web.broken = {"DailyMarketReportOpt"}
        failures = self.run_once()
        self.assertIsNotNone(failures["options"])
        self.assertIsNotNone(failures["delta"])  # 沒有行情日期就無法標示 Delta 是哪一天
        self.assertEqual(self.load("index.json")["sources"]["options"]["latest"], "2026-12-22")

    def test_days_accumulate_without_filling_gaps(self):
        self.run_once()
        self.web.edits["DailyMarketReportOpt"] = lambda rows: [r | {"Date": "20261224"} for r in rows]
        self.run_once()
        days = self.load("index.json")["sources"]["options"]["days"]
        self.assertEqual(sorted(days), ["2026-12-22", "2026-12-24"])

    def test_changed_format_is_reported(self):
        self.web.edits["DailyMarketReportFut"] = lambda rows: [
            {k: v for k, v in r.items() if k != "Last"} for r in rows]
        self.assertIn("Last", self.run_once()["futures"])
        self.web.edits["DailyMarketReportFut"] = lambda rows: [r | {"Last": "暫停"} for r in rows]
        self.assertIn("暫停", self.run_once()["futures"])

    def test_partial_institutional_data_is_not_saved(self):
        self.run_once()
        before = self.snapshot()
        name = "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
        self.web.edits[name] = lambda rows: [r | {"Date": "20261223"} for r in rows]
        self.assertIn("不齊全", self.run_once()["institutional"])
        after = self.snapshot()
        self.assertEqual({k: v for k, v in after.items() if k.startswith("institutional")},
                         {k: v for k, v in before.items() if k.startswith("institutional")})

    def test_options_without_call_put_are_rejected(self):
        name = "MarketDataOfMajorInstitutionalTradersDetailsOfCallsAndPutsBytheDate"
        self.web.edits[name] = lambda rows: [{k: v for k, v in r.items() if k != "CallPut"} for r in rows]
        self.assertIn("CallPut", self.run_once()["institutional"])

    def test_delta_is_only_saved_before_the_afternoon_release(self):
        self.run_once(NOW.replace(hour=15))
        self.assertFalse((self.out / "delta").exists())
        self.run_once()
        before = self.load("delta/2026-12-22.json")
        # 隔天行情還沒更新時，新的 Delta 不能寫進舊日期。
        self.web.edits["DailyOptionsDelta"] = lambda rows: [r | {"Delta": "0.1111"} for r in rows]
        self.run_once(NOW + timedelta(days=1))
        self.assertEqual(self.load("delta/2026-12-22.json"), before)
        # 同一天早上的補充更新要採用。
        self.run_once(NOW + timedelta(minutes=30))
        self.assertNotEqual(self.load("delta/2026-12-22.json"), before)

    def test_taiex_combines_prices_and_turnover(self):
        self.run_once()
        self.assertEqual(self.load("taiex/2026-12-24.json")["payload"], {
            "open": 37460.48, "high": 38215.63, "low": 37460.48, "close": 38040.02,
            "change": 768.89, "turnover": 588294518817})
        self.assertEqual(self.load("taiex/2026-12-23.json")["payload"]["change"], -1396.36)

    def test_taiex_is_not_saved_when_the_two_files_disagree(self):
        self.web.edits["FMTQIK"] = lambda rows: rows[:-1]
        self.assertIn("日期不一致", self.run_once()["taiex"])
        self.web.edits["FMTQIK"] = lambda rows: [r | {"TAIEX": "1"} for r in rows]
        self.assertIn("收盤指數不一致", self.run_once()["taiex"])
        self.assertFalse((self.out / "taiex").exists())

    def test_sector_changes_are_signed_and_derived_indices_are_dropped(self):
        self.run_once()
        rows = {r[0]: r[1:] for r in self.load("sector_indices/2026-12-24.json")["payload"]["rows"]}
        self.assertEqual(set(rows), {"未含電子指數", "電子工業類指數", "半導體類指數",
                                     "資訊服務類指數", "航運類指數", "金融保險類指數"})
        self.assertEqual(rows["半導體類指數"], [1306.13, 27.68])
        self.assertEqual(rows["資訊服務類指數"], [296.09, -4.45])
        # 沒有前一日收盤的指數用 "--" 表示，只有那一格留空。
        self.web.edits["MI_INDEX"] = lambda rows: [
            r | {"漲跌": "", "漲跌點數": "--"} if r["指數"] == "航運類指數" else r for r in rows]
        self.assertIsNone(self.run_once()["sector_indices"])
        rows = {r[0]: r[1:] for r in self.load("sector_indices/2026-12-24.json")["payload"]["rows"]}
        self.assertEqual(rows["航運類指數"], [208.87, None])
        self.web.edits["MI_INDEX"] = lambda rows: [r for r in rows if r["指數"] != "半導體類指數"]
        self.assertIn("半導體類指數", self.run_once()["sector_indices"])

    def test_large_traders_keep_only_taiex_futures(self):
        self.run_once()
        table = self.load("large_traders/2026-12-24.json")["payload"]
        rows = {(r[0], r[1]): r[2:] for r in table["rows"]}
        self.assertEqual({k[0] for k in rows}, {"202701", "weekly", "all"})
        self.assertEqual(rows["all", "specific"], [91856, 63348, 100116, 87648, 128715])
        self.web.edits["OpenInterestOfLargeTradersFutures"] = lambda rows: [
            r for r in rows if r["SettlementMonth"] != "999912"]
        self.assertIn("合計", self.run_once()["large_traders"])

    def test_bad_roc_dates_are_rejected(self):
        for bad in ("20261224", "115122", "1151332"):
            self.web.edits["MI_INDEX"] = lambda rows, bad=bad: [r | {"日期": bad} for r in rows]
            self.assertIn("日期格式不明", self.run_once()["sector_indices"])

    def test_blank_rows_and_short_dates_are_rejected(self):
        blank = {"Volume": "0", "SettlementPrice": "-", "OpenInterest": "-"}
        self.web.edits["DailyMarketReportOpt"] = lambda rows: [r | blank for r in rows]
        self.assertIn("空白", self.run_once()["options"])
        self.web.edits["DailyMarketReportOpt"] = lambda rows: [r | {"Date": "2026122"} for r in rows]
        self.assertIn("日期格式不明", self.run_once()["options"])

    def test_broken_history_does_not_stop_the_index(self):
        self.run_once()
        (self.out / "fx" / "2026-01-02.json").write_text("{", "utf-8")
        self.assertIn("損壞", self.run_once()["fx"])
        sources = self.load("index.json")["sources"]
        self.assertNotIn("2026-01-02", sources["fx"]["days"])
        self.assertIsNone(sources["options"]["error"])


if __name__ == "__main__":
    unittest.main()
