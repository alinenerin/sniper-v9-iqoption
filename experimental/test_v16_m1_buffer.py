import unittest

from current_iq import IQOptionReadonly
from market_data_contract import closed_candles


class TestSnapshotBatchM3(unittest.TestCase):
    def test_batch_derives_m3_from_m1_without_unsupported_provider_call(self):
        reader = object.__new__(IQOptionReadonly)
        reader.connected = True
        reader.api = object()
        reader.assets = lambda _instrument: {"ok": True, "assets": []}
        start = (1_700_000_000 // 180) * 180
        m1_rows = [
            {"symbol": "EURUSD", "timeframe": "M1", "timestamp": start + i * 60,
             "open": 1.0 + i / 10000, "high": 1.01 + i / 10000,
             "low": .99 + i / 10000, "close": 1.005 + i / 10000,
             "volume": 1}
            for i in range(360)
        ]
        calls = []
        snapshot_order = []

        def fake_realtime(*_args):
            snapshot_order.append('realtime')
            return {"ok": True, "candles": [{"timestamp": 1_700_000_000, "close": 1.234}],
                    "retrieved_at": 1_700_000_001, "source": "IQ_OPTION_DIRECT", "read_only": True}

        reader.realtime_candles = fake_realtime

        def fake_candles(symbol, interval, count, market_type, allow_cache):
            calls.append((interval, count))
            snapshot_order.append(interval)
            if interval == 60:
                return {"status": "OK", "freshness_status": "PASS", "candles": m1_rows}
            if interval == 300:
                return {"status": "OK", "candles": [{"timestamp": start, "open": 1,
                         "high": 1.1, "low": .9, "close": 1.05}]}
            raise AssertionError(f"unexpected provider interval: {interval}")

        reader.candles = fake_candles
        result = reader.snapshot_batch(["EURUSD"])

        self.assertTrue(result["ok"])
        self.assertEqual(calls, [(60, 1001), (300, 31)])
        self.assertEqual(snapshot_order, [60, 300, 'realtime'])
        self.assertEqual(result['symbols']['EURUSD']['quote'], 1.234)
        self.assertEqual(result['symbols']['EURUSD']['realtime_retrieved_at'], 1_700_000_001)
        self.assertEqual(result['symbols']['EURUSD']['quote_candle_bucket_timestamp'], 1_700_000_000)
        m3 = result["symbols"]["EURUSD"]["m3"]
        self.assertEqual(m3["status"], "OK")
        self.assertEqual(m3["source"], "IQ_OPTION_M1_AGGREGATED_3M")
        self.assertEqual(len(m3["candles"]), 120)
        self.assertEqual(m3["candles"][0]["timeframe"], "M3")


    def test_batch_requests_open_bar_buffer_for_m1_and_keeps_m5_count(self):
        reader = object.__new__(IQOptionReadonly)
        reader.connected = True
        reader.api = object()
        reader.assets = lambda _instrument: {"ok": True, "assets": []}
        start = (1_700_000_000 // 180) * 180
        now = start + 1000 * 60 + 30
        m1_rows = [
            {"timestamp": start + i * 60, "open": 1 + i / 10000,
             "high": 1.01 + i / 10000, "low": .99 + i / 10000,
             "close": 1.005 + i / 10000, "volume": 1}
            for i in range(1001)
        ]
        m5_rows = [
            {"timestamp": start + i * 300, "open": 1, "high": 1.1,
             "low": .9, "close": 1.05, "volume": 1}
            for i in range(31)
        ]
        calls = []

        def fake_candles(symbol, interval, count, market_type, allow_cache):
            calls.append((interval, count))
            rows = m1_rows if interval == 60 else m5_rows
            return {"status": "OK", "freshness_status": "PASS", "candles": rows}

        reader.candles = fake_candles
        reader.realtime_candles = lambda *_args: {"ok": False, "candles": []}
        result = reader.snapshot_batch(["EURUSD"])

        self.assertTrue(result["ok"])
        self.assertEqual(calls, [(60, 1001), (300, 31)])
        collected = result["symbols"]["EURUSD"]
        self.assertEqual(len(collected["m1"]["candles"]), 1001)
        self.assertEqual(len(collected["m5"]["candles"]), 31)
        self.assertEqual(len(closed_candles(m1_rows, 60, now=now)), 1000)
        self.assertGreater(m1_rows[-1]["timestamp"] + 60, now)


if __name__ == "__main__":
    unittest.main()
