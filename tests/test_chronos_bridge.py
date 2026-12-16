"""Offline tests for Chronos-2 shadow bridge (fake pipeline, no download)."""
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.forecasting.chronos_bridge import ChronosBridge


def _series(start=1.1000, drift=0.0, n=200, wiggle=0.00005):
    return [start + drift * i + wiggle * math.sin(i / 3.0) for i in range(n)]


class _FakeChronosPipeline:
    """Mimics Chronos2Pipeline.predict_quantiles output shape."""

    def __init__(self, factors):
        self.factors = factors  # per-series multiplier on last price
        self.calls = 0

    def predict_quantiles(self, inputs, prediction_length=4,
                          quantile_levels=None):
        self.calls += 1
        quantiles = []
        for series, factor in zip(inputs, self.factors):
            last = float(series[-1])
            target = last * factor
            rows = []
            for step in range(1, prediction_length + 1):
                value = last + (target - last) * step / prediction_length
                rows.append([value * 0.999, value, value * 1.001])
            quantiles.append(rows)
        return quantiles, None


class ChronosBridgeTests(unittest.TestCase):
    def _bridge_with_fake(self, factors):
        bridge = ChronosBridge()
        bridge.model = _FakeChronosPipeline(factors)
        return bridge

    def test_batch_opposite_directions_one_call(self):
        bridge = self._bridge_with_fake([1.0002, 0.9998])
        results = bridge.forecast_batch(
            {"EURUSD": _series(), "GBPUSD": _series(start=1.2700)},
            horizon=4)
        self.assertEqual(bridge.model.calls, 1)
        self.assertEqual(results["EURUSD"]["direction"], "UP")
        self.assertEqual(results["GBPUSD"]["direction"], "DOWN")
        for item in results.values():
            self.assertEqual(item["status"], "inference_ok")
            self.assertEqual(item["source"], "CHRONOS2_REAL")
            self.assertEqual(item["role"], "advisory_shadow")
            self.assertTrue(item["read_only"])
            self.assertFalse(item["execution_allowed"])
            self.assertIsNotNone(item["variation_pct"])

    def test_short_series_blocked_without_affecting_others(self):
        bridge = self._bridge_with_fake([1.0002])
        results = bridge.forecast_batch(
            {"EURUSD": _series(), "USDJPY": [150.0, 150.1]}, horizon=4)
        self.assertEqual(results["EURUSD"]["status"], "inference_ok")
        self.assertEqual(results["USDJPY"]["status"], "blocked")
        self.assertEqual(results["USDJPY"]["reason"], "INSUFFICIENT_CANDLES")
        self.assertIsNone(results["USDJPY"]["source"])

    def test_unavailable_model_blocks_all_never_fake_real(self):
        bridge = ChronosBridge()
        bridge._load_model = lambda: False
        bridge._load_error = "CHRONOS_PACKAGE_UNAVAILABLE:ImportError"
        results = bridge.forecast_batch({"EURUSD": _series()}, horizon=4)
        item = results["EURUSD"]
        self.assertEqual(item["status"], "blocked")
        self.assertIn("CHRONOS_PACKAGE_UNAVAILABLE", item["reason"])
        self.assertIsNone(item["source"])
        self.assertEqual(item["confidence"], 0.0)

    def test_confidence_bounds_and_direction_strength(self):
        bridge = self._bridge_with_fake([1.0002, 1.000001])
        results = bridge.forecast_batch(
            {"EURUSD": _series(), "GBPUSD": _series(start=1.2700)},
            horizon=4)
        for item in results.values():
            self.assertGreaterEqual(item["confidence"], 0.0)
            self.assertLessEqual(item["confidence"], 1.0)
        self.assertEqual(results["EURUSD"]["direction"], "UP")
        self.assertGreater(results["EURUSD"]["confidence"], 0.5)
        self.assertEqual(results["GBPUSD"]["direction"], "NEUTRAL")
        self.assertLessEqual(results["GBPUSD"]["confidence"], 0.5)


if __name__ == "__main__":
    unittest.main()
