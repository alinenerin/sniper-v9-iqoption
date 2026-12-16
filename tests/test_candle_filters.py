"""Advisory candle filters ported from the legacy repositories."""
import unittest

from core.candle_filters import (
    ema_cascade, evaluate_candle_filters, marubozu, payout_ok, wick_rejection,
)
from scripts.scan_issue_summary import build_issue_summary


def candle(open_, high, low, close):
    return {"open": open_, "high": high, "low": low, "close": close}


class MarubozuTest(unittest.TestCase):
    def test_bullish_marubozu_detected(self):
        result = marubozu(candle(1.1000, 1.10105, 1.09995, 1.1010))
        self.assertTrue(result["detected"])
        self.assertEqual(result["direction"], "CALL")
        self.assertGreaterEqual(result["body_ratio"], 0.90)

    def test_bearish_marubozu_detected(self):
        result = marubozu(candle(1.1010, 1.10105, 1.09995, 1.1000))
        self.assertTrue(result["detected"])
        self.assertEqual(result["direction"], "PUT")

    def test_small_body_is_not_marubozu(self):
        result = marubozu(candle(1.1000, 1.1020, 1.0980, 1.1005))
        self.assertFalse(result["detected"])
        self.assertIsNone(result["direction"])

    def test_missing_candle_is_insufficient_data(self):
        self.assertEqual(marubozu(None)["status"], "insufficient_data")
        self.assertFalse(marubozu({})["detected"])


class WickRejectionTest(unittest.TestCase):
    def test_long_upper_wick_rejects_buyers(self):
        result = wick_rejection(candle(1.1000, 1.1040, 1.0998, 1.1005))
        self.assertTrue(result["detected"])
        self.assertEqual(result["direction"], "PUT")
        self.assertGreaterEqual(result["upper_wick_ratio"], 0.35)

    def test_long_lower_wick_rejects_sellers(self):
        result = wick_rejection(candle(1.1005, 1.1007, 1.0965, 1.1000))
        self.assertTrue(result["detected"])
        self.assertEqual(result["direction"], "CALL")

    def test_balanced_candle_has_no_rejection(self):
        result = wick_rejection(candle(1.1000, 1.1012, 1.0996, 1.1008))
        self.assertFalse(result["detected"])


class EmaCascadeTest(unittest.TestCase):
    @staticmethod
    def trend_candles(count=260, step=0.0002):
        rows = []
        price = 1.1000
        for _ in range(count):
            rows.append(candle(price, max(price, price + step) + abs(step) / 2,
                               min(price, price + step) - abs(step) / 2,
                               price + step))
            price += step
        return rows

    def test_rising_cascade_aligned_call_4_of_4(self):
        result = ema_cascade(self.trend_candles())
        self.assertTrue(result["aligned"])
        self.assertEqual(result["direction"], "CALL")
        self.assertEqual(result["strength"], 4)
        self.assertEqual(result["status"], "ok")

    def test_falling_cascade_aligned_put(self):
        result = ema_cascade(self.trend_candles(step=-0.0002))
        self.assertTrue(result["aligned"])
        self.assertEqual(result["direction"], "PUT")

    def test_flat_market_not_aligned(self):
        rows = [candle(1.1000, 1.1001, 1.0999, 1.1000) for _ in range(260)]
        result = ema_cascade(rows)
        self.assertFalse(result["aligned"])

    def test_short_history_is_partial_not_invented(self):
        result = ema_cascade(self.trend_candles(count=60))
        self.assertEqual(result["status"], "partial")
        self.assertIsNone(result["emas"]["ema200"])
        self.assertIsNotNone(result["emas"]["ema50"])

    def test_too_short_is_insufficient(self):
        self.assertEqual(ema_cascade(self.trend_candles(count=5))["status"],
                         "insufficient_data")


class PayoutTest(unittest.TestCase):
    def test_percent_and_fraction_forms(self):
        self.assertTrue(payout_ok(85))
        self.assertTrue(payout_ok(0.85))
        self.assertFalse(payout_ok(75))
        self.assertFalse(payout_ok(0.75))

    def test_unknown_payout_never_blocks(self):
        self.assertIsNone(payout_ok(None))
        self.assertIsNone(payout_ok("n/a"))
        self.assertIsNone(payout_ok(0))


class EvaluateTest(unittest.TestCase):
    def test_structured_advisory_output(self):
        rows = EmaCascadeTest.trend_candles()
        result = evaluate_candle_filters(rows)
        self.assertTrue(result["advisory"])
        self.assertFalse(result["affects_approval"])
        self.assertFalse(result["execution_allowed"])
        self.assertIsNone(result["payout_ok"])  # unknown, not failure
        self.assertEqual(result["candles_used"], 260)

    def test_summary_shows_filter_line_only_when_relevant(self):
        analysis = {
            "symbol": "EURUSD", "score": 80.0, "approved": False,
            "signal_actionable": False, "direction_confirmed": "NEUTRAL",
            "direction_votes": {}, "vetoes": ["DIRECTION_UNCONFIRMED"],
            "candle_filters": evaluate_candle_filters(
                EmaCascadeTest.trend_candles(), payout=75),
        }
        report = {"mode": "read_only", "execution_allowed": False,
                  "binary": {"status": "completed", "analyses": [analysis]},
                  "forex": {"status": "not_requested", "analyses": []}}
        summary = build_issue_summary(report)
        self.assertIn("filtros:", summary)
        self.assertIn("EMA 4/4 CALL", summary)
        self.assertIn("payout <80%", summary)

        neutral = dict(analysis)
        neutral["candle_filters"] = evaluate_candle_filters(
            [candle(1.1000, 1.1001, 1.0999, 1.1000) for _ in range(260)],
            payout=90)
        report["binary"]["analyses"] = [neutral]
        self.assertNotIn("filtros:", build_issue_summary(report))


if __name__ == "__main__":
    unittest.main()
