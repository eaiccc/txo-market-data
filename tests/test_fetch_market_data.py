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


if __name__ == "__main__":
    unittest.main()
