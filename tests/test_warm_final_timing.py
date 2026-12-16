from __future__ import annotations
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.warm_final_timing import LIVE_SOURCE, build_warm_timing


class WarmFinalTimingTest(unittest.TestCase):
    @staticmethod
    def fixture(now=1_800_000_000.0, symbols=("EURUSD",)):
        data = {"ok": True, "ready": True, "observed_timestamp": now,
                "symbols": {}}
        for symbol in symbols:
            market = "OTC" if symbol.endswith("-OTC") else "REAL"
            m1_anchor = int(now // 60) * 60 - 60
            m5_anchor = int(now // 300) * 300 - 300
            def lane(interval, count, anchor):
                return {
                    "status": "OK", "provider_status": "OK",
                    "validation_status": "PASS", "freshness_status": "PASS",
                    "symbol_requested": symbol, "market_type": market,
                    "source": LIVE_SOURCE, "cache_used": True, "read_only": True,
                    "stream_fresh": True, "stream_update_age_seconds": 1.0,
                    "observed_timestamp": now,
                    "candles": [{"timestamp": anchor - (count-i-1)*interval,
                                 "open": 1.0, "high": 1.01, "low": .99,
                                 "close": 1.001, "volume": 10}
                                for i in range(count)],
                }
            data["symbols"][symbol] = {"m1": lane(60, 1000, m1_anchor),
                                       "m5": lane(300, 30, m5_anchor)}
        return data

    def test_verified_fresh_snapshot_allows_timing_evidence(self):
        symbols = ("EURUSD", "USDJPY")
        report = build_warm_timing(self.fixture(symbols=symbols), list(symbols))
        self.assertTrue(report["validation"]["ok"])
        for symbol in symbols:
            self.assertEqual(report["symbols"][symbol]["status"], "ok")
            self.assertEqual(report["symbols"][symbol]["m1"]["source"], LIVE_SOURCE)
            self.assertTrue(report["symbols"][symbol]["m5"]["closed_candle_count"] >= 25)
        self.assertTrue(report["read_only"])
        self.assertFalse(report["execution_allowed"])

    def test_stale_stream_and_bad_provenance_block_only_affected_pair(self):
        fixture = self.fixture(symbols=("EURUSD", "GBPUSD"))
        fixture["symbols"]["EURUSD"]["m1"]["stream_update_age_seconds"] = 120
        fixture["symbols"]["GBPUSD"]["m5"]["symbol_requested"] = "USDJPY"
        report = build_warm_timing(fixture, ["EURUSD", "GBPUSD"])
        self.assertEqual(report["symbols"]["EURUSD"]["m1"]["status"], "blocked")
        self.assertIn("LIVE_STREAM_NOT_FRESH", report["symbols"]["EURUSD"]["m1"]["reason"])
        self.assertEqual(report["symbols"]["GBPUSD"]["m5"]["status"], "blocked")
        self.assertIn("SYMBOL_OR_MARKET_PROVENANCE_MISMATCH", report["symbols"]["GBPUSD"]["m5"]["reason"])
        self.assertFalse(report["validation"]["ok"])

    def test_incomplete_m5_cannot_be_used_as_confirmation(self):
        fixture = self.fixture()
        fixture["symbols"]["EURUSD"]["m5"]["candles"] = fixture["symbols"]["EURUSD"]["m5"]["candles"][-10:]
        report = build_warm_timing(fixture, ["EURUSD"])
        self.assertEqual(report["symbols"]["EURUSD"]["m5"]["status"], "blocked")
        self.assertIn("INSUFFICIENT_CANDLES", report["symbols"]["EURUSD"]["m5"]["reason"])


if __name__ == "__main__":
    unittest.main()
