import unittest

from scripts.fast_watch import evaluate_snapshot


def candles(n, start=1.0, step=0.001):
    rows = []
    price = start
    for _ in range(n):
        rows.append({"open": price, "high": price + step, "low": price,
                     "close": price + step})
        price += step
    return rows


def lane(rows, age=10):
    return {"source": "IQ_OPTION_DIRECT_LIVE_STREAM_BUFFER", "candles": rows,
            "status": "OK", "validation_status": "PASS",
            "freshness_status": "PASS", "cache_used": True,
            "provider_cache_used": True, "stream_fresh": True,
            "closed_candle_age_seconds": age, "stream_update_age_seconds": 2,
            "closed_candle_count": len(rows), "read_only": True}


def snapshot(m1=None, m5=None):
    pair = {"m1": lane(m1 if m1 is not None else candles(1000)),
            "m5": lane(m5 if m5 is not None else candles(40), age=100)}
    return {"ok": True, "ready": True, "read_only": True,
            "execution_allowed": False, "executor_enabled": False,
            "symbols": {"EURUSD": pair}}


class FastWatchTest(unittest.TestCase):
    def test_candidate_detected(self):
        result = evaluate_snapshot(snapshot(), symbols=("EURUSD",))
        self.assertTrue(result["has_candidate"])
        self.assertEqual(result["candidates"][0]["direction"], "CALL")
        self.assertGreaterEqual(result["candidates"][0]["fast_score"], 70)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["execution_allowed"])

    def test_no_candidate_when_m5_disagrees(self):
        down_m5 = candles(40, start=2.0, step=-0.001)
        result = evaluate_snapshot(snapshot(m5=down_m5), symbols=("EURUSD",))
        self.assertFalse(result["has_candidate"])
        self.assertIsNone(result["pairs"][0]["direction"])

    def test_stale_pair_fail_closed(self):
        snap = snapshot()
        snap["symbols"]["EURUSD"]["m1"]["closed_candle_age_seconds"] = 999
        result = evaluate_snapshot(snap, symbols=("EURUSD",))
        self.assertFalse(result["has_candidate"])
        self.assertTrue(result["pairs"][0]["blocked"])

    def test_missing_pair_fail_closed(self):
        result = evaluate_snapshot({"read_only": True, "execution_allowed": False,
                                    "executor_enabled": False, "symbols": {}},
                                   symbols=("EURUSD",))
        self.assertFalse(result["has_candidate"])
        self.assertTrue(result["pairs"][0]["blocked"])

    def test_threshold_configurable(self):
        result = evaluate_snapshot(snapshot(), threshold=101, symbols=("EURUSD",))
        self.assertFalse(result["has_candidate"])


if __name__ == "__main__":
    unittest.main()
