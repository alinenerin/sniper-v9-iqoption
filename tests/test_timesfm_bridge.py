"""Offline TimesFM bridge tests with a fake model (no download, no torch)."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.forecasting.google_timesfm_bridge import (
    TimesFMBridge,
    classify_variation,
    direction_threshold_pct,
    volatility_pct,
)


def _series(start=1.1000, step_pct=0.002, n=200, wiggle_pct=0.004):
    """Deterministic low-volatility FX-like M1 series."""
    prices = []
    price = start
    for i in range(n):
        wiggle = wiggle_pct if i % 2 == 0 else -wiggle_pct
        price *= 1.0 + (step_pct + wiggle) / 100.0
        prices.append(price)
    return prices


class _FakeModel:
    """Forecasts +0.015% for series starting above 1.05, -0.015% below."""

    def __init__(self):
        self.calls = 0

    def forecast(self, horizon, inputs):
        self.calls += 1
        point = []
        for series in inputs:
            last = float(series[-1])
            drift = 0.00015 if float(series[0]) > 1.05 else -0.00015
            point.append([last * (1.0 + drift * (i + 1) / horizon)
                          for i in range(horizon)])
        return np.array(point), np.zeros((len(inputs), horizon, 10))


class TimesFmBridgeTest(unittest.TestCase):
    def _bridge_with_fake(self):
        bridge = TimesFMBridge()
        fake = _FakeModel()
        bridge.model = fake
        bridge._load_model = lambda: True
        return bridge, fake

    def test_batch_opposite_directions_one_call(self):
        bridge, fake = self._bridge_with_fake()
        results = bridge.forecast_batch({
            "EURUSD": _series(start=1.1000),
            "USDJPY": _series(start=0.9000),
        })
        self.assertEqual(fake.calls, 1)
        self.assertEqual(results["EURUSD"]["direction"], "UP")
        self.assertEqual(results["USDJPY"]["direction"], "DOWN")
        for item in results.values():
            self.assertEqual(item["status"], "inference_ok")
            self.assertEqual(item["source"], "TIMESFM_REAL")
            self.assertGreater(item["confidence"], 0.5)
            self.assertLessEqual(item["confidence"], 1.0)
            self.assertFalse(item["execution_allowed"])

    def test_calibrated_threshold_classifies_typical_fx_move(self):
        # Old fixed threshold: 0.05% -> NEUTRAL. Calibrated: ~0.01% -> UP.
        prices = _series()
        vol = volatility_pct(prices)
        self.assertIsNotNone(vol)
        threshold = direction_threshold_pct(vol, horizon=4)
        self.assertLess(threshold, 0.05)
        direction, confidence, used = classify_variation(0.015, vol, horizon=4)
        self.assertEqual(direction, "UP")
        self.assertGreater(confidence, 0.5)
        self.assertEqual(used, round(threshold, 6))

    def test_short_series_blocked_without_hurting_others(self):
        bridge, _ = self._bridge_with_fake()
        results = bridge.forecast_batch({
            "EURUSD": _series(),
            "GBPUSD": [1.27, 1.271],
        })
        self.assertEqual(results["EURUSD"]["status"], "inference_ok")
        self.assertEqual(results["GBPUSD"]["status"], "blocked")
        self.assertEqual(results["GBPUSD"]["reason"], "INSUFFICIENT_CANDLES")
        self.assertIsNone(results["GBPUSD"]["source"])

    def test_model_unavailable_all_blocked_never_fallback_as_real(self):
        bridge = TimesFMBridge()
        bridge._load_model = lambda: False
        results = bridge.forecast_batch({
            "EURUSD": _series(),
            "USDJPY": _series(start=0.9),
        })
        for item in results.values():
            self.assertEqual(item["status"], "blocked")
            self.assertEqual(item["reason"], "TIMESFM_MODEL_UNAVAILABLE")
            self.assertNotEqual(item["source"], "TIMESFM_REAL")
            self.assertNotEqual(item["source"], "FALLBACK")

    def test_confidence_bounds_and_neutral_low(self):
        for var in (-0.2, -0.015, -0.001, 0.0, 0.001, 0.015, 0.2):
            direction, confidence, _ = classify_variation(var, 0.01, horizon=4)
            self.assertGreaterEqual(confidence, 0.0)
            self.assertLessEqual(confidence, 1.0)
            if direction == "NEUTRAL":
                self.assertLessEqual(confidence, 0.5)
            else:
                self.assertGreater(confidence, 0.5)
                self.assertTrue(math.isfinite(confidence))


if __name__ == "__main__":
    unittest.main()
