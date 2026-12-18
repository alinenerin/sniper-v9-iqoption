"""Inconsistency veto: opposing marubozu + opposing short momentum.

Case that motivated the rule (2026-12-18): AUDUSD PUT official signal,
score 81.0, unanimous PUT votes, but the last closed M1 candle was a CALL
marubozu and short momentum was rising against the PUT; the signal lost.
The veto must block only on positive evidence of BOTH conditions together;
missing/insufficient evidence never blocks.
"""
import unittest
from datetime import datetime, timezone

from core.inconsistency_veto import (
    INCONSISTENCY_VETO_CODE, evaluate_inconsistency_veto,
)
from scripts.generate_scan_report import (
    _apply_inconsistency_veto, _finalize_signal_actionability, _iso,
    _mode_contract,
)
from scripts.scan_issue_summary import build_issue_summary
from scripts.signal_reporting import add_signal_fields, build_signal_collections

BASE_EPOCH = 1_797_590_400  # aligned M1 boundary


def candle(index, open_, high, low, close):
    return {"timestamp": BASE_EPOCH + index * 60, "open": open_,
            "high": high, "low": low, "close": close, "volume": 100}


def rising_series(count=20, last_body=0.00055, wick=0.00025):
    """Gradually rising closes; last candle is a CALL marubozu."""
    rows = []
    price = 0.646000
    for index in range(count - 1):
        close = price + 0.00005
        rows.append(candle(index, price, close + wick, price - wick, close))
        price = close
    rows.append(candle(count - 1, price, price + last_body, price,
                       price + last_body))
    return rows


class EvaluateInconsistencyVetoTest(unittest.TestCase):
    def test_audusd_like_case_vetoes_put(self):
        result = evaluate_inconsistency_veto(rising_series(), "PUT")
        self.assertTrue(result["vetoed"])
        self.assertEqual(result["code"], INCONSISTENCY_VETO_CODE)
        self.assertEqual(result["marubozu"]["direction"], "CALL")
        self.assertTrue(result["marubozu"]["relevant_size"])
        self.assertGreater(result["momentum_3"], 0)
        self.assertGreater(result["momentum_5"], 0)
        self.assertFalse(result["execution_allowed"])

    def test_no_opposing_marubozu_passes(self):
        rows = rising_series()
        last = rows[-1]
        # Same rising momentum, but the last candle has long wicks and a
        # small body: no marubozu, so no veto.
        rows[-1] = candle(19, last["open"], last["close"] + 0.00040,
                          last["open"] - 0.00040, last["open"] + 0.00005)
        result = evaluate_inconsistency_veto(rows, "PUT")
        self.assertFalse(result["vetoed"])
        self.assertFalse(result["marubozu"]["detected"])
        self.assertGreater(result["momentum_3"], 0)

    def test_aligned_marubozu_passes(self):
        # CALL marubozu + rising momentum agrees with a CALL signal.
        result = evaluate_inconsistency_veto(rising_series(), "CALL")
        self.assertFalse(result["vetoed"])

    def test_opposing_marubozu_but_aligned_momentum_passes(self):
        rows = []
        price = 0.647000
        for index in range(19):
            close = price - 0.00010
            rows.append(candle(index, price, price + 0.00025,
                               close - 0.00025, close))
            price = close
        # Last candle bounces as a CALL marubozu, but 3/5-candle momentum
        # is still down (aligned with PUT): only one condition, no veto.
        rows.append(candle(19, price, price + 0.00015, price, price + 0.00015))
        result = evaluate_inconsistency_veto(rows, "PUT")
        self.assertTrue(result["marubozu"]["detected"])
        self.assertEqual(result["marubozu"]["direction"], "CALL")
        self.assertLess(result["momentum_3"], 0)
        self.assertLess(result["momentum_5"], 0)
        self.assertFalse(result["vetoed"])

    def test_tiny_opposing_marubozu_passes(self):
        # Relevant-size guard: a minuscule marubozu against a much larger
        # median range is noise and must not veto.
        rows = rising_series(last_body=0.00010, wick=0.00100)
        result = evaluate_inconsistency_veto(rows, "PUT")
        self.assertTrue(result["marubozu"]["detected"])
        self.assertFalse(result["marubozu"]["relevant_size"])
        self.assertGreater(result["momentum_3"], 0)
        self.assertGreater(result["momentum_5"], 0)
        self.assertFalse(result["vetoed"])

    def test_insufficient_data_never_blocks(self):
        result = evaluate_inconsistency_veto(rising_series(count=5), "PUT")
        self.assertFalse(result["vetoed"])
        self.assertEqual(result["status"], "insufficient_data")
        self.assertFalse(evaluate_inconsistency_veto([], "PUT")["vetoed"])
        self.assertFalse(evaluate_inconsistency_veto(None, "PUT")["vetoed"])
        self.assertFalse(
            evaluate_inconsistency_veto(rising_series(), "NEUTRAL")["vetoed"])

    def test_symmetric_call_veto(self):
        rows = []
        price = 0.647000
        for index in range(19):
            close = price - 0.00005
            rows.append(candle(index, price, price + 0.00025,
                               close - 0.00025, close))
            price = close
        rows.append(candle(19, price, price, price - 0.00055, price - 0.00055))
        result = evaluate_inconsistency_veto(rows, "CALL")
        self.assertTrue(result["vetoed"])
        self.assertEqual(result["marubozu"]["direction"], "PUT")
        self.assertLess(result["momentum_3"], 0)
        self.assertLess(result["momentum_5"], 0)


class ApplyInconsistencyVetoIntegrationTest(unittest.TestCase):
    def make_analysis(self, observed_at, *, market="binary", approved=True):
        last_start = BASE_EPOCH + 19 * 60
        return {
            "market": market,
            "symbol": "AUDUSD" if market == "binary" else "AUDUSD-OTC",
            "approved": approved,
            "score": 81.0,
            "direction_confirmed": "PUT",
            "direction_calculated": "PUT",
            "direction_votes": {"smc": "PUT", "xgboost": "PUT",
                                "m5_engine": "PUT"},
            "vetoes": [],
            "explanation": "SHARED_AI_APPROVED",
            "candle_timing": {
                "source": "READONLY_GATEWAY_DIRECT_PER_SYMBOL_NO_CACHE",
                "cache_used": False,
                "last_candle_timestamp_utc": _iso(last_start),
                "closed_candle_age_seconds": 30.0,
            },
            "m5_confirmation": {
                "confirmed": True,
                "reason": None,
                "latest_completed_candle_close_utc": _iso(
                    observed_at.timestamp() - 30),
                "execution_allowed": False,
            },
        }

    def observed_at(self):
        # 30s after the last fixture candle (index 19) closes.
        return datetime.fromtimestamp(BASE_EPOCH + 20 * 60 + 30,
                                      tz=timezone.utc)

    def test_approved_signal_blocked_shadow_recorded_no_official(self):
        observed = self.observed_at()
        analysis = self.make_analysis(observed)
        _apply_inconsistency_veto(analysis, rising_series(), observed)
        self.assertFalse(analysis["approved"])
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn(INCONSISTENCY_VETO_CODE, analysis["vetoes"])
        veto = analysis["inconsistency_veto"]
        self.assertTrue(veto["vetoed"])
        self.assertTrue(veto["would_have_been_approved"])
        # Neither score mode can bypass the veto.
        modes = _mode_contract(analysis)
        self.assertFalse(modes["score_mode"]["approved"])
        self.assertFalse(modes["no_score_mode"]["approved"])

        _finalize_signal_actionability(analysis, observed)
        self.assertFalse(analysis["approved"])
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn(INCONSISTENCY_VETO_CODE,
                      analysis["actionability_reasons"])

        shadow = veto["shadow"]
        self.assertTrue(shadow["would_have_been_approved"])
        self.assertTrue(shadow["would_have_been_actionable"])
        self.assertEqual(shadow["direction"], "PUT")
        self.assertEqual(shadow["score"], 81.0)
        self.assertIsNotNone(shadow["planned_entry_timestamp_utc"])
        self.assertIsNotNone(shadow["planned_expiry_timestamp_utc"])
        self.assertEqual(shadow["outcome_status"], "pending_expiration")
        self.assertIsNone(shadow["hypothetical_result"])

        add_signal_fields(analysis, observed.isoformat())
        self.assertFalse(analysis["signal_emitted"])
        self.assertIsNone(analysis["signal"])
        self.assertIn(INCONSISTENCY_VETO_CODE, analysis["user_message"])
        collections = build_signal_collections([analysis])
        self.assertEqual(collections["signals_emitted"], [])
        self.assertEqual(collections["signals_actionable"], [])

        report = {"mode": "read_only", "execution_allowed": False,
                  "binary": {"status": "completed", "analyses": [analysis]},
                  "forex": {"status": "not_requested", "analyses": []}}
        summary = build_issue_summary(report)
        self.assertIn(INCONSISTENCY_VETO_CODE, summary)
        self.assertNotIn("SINAL OFICIAL", summary)

    def test_otc_lane_also_blocked(self):
        observed = self.observed_at()
        analysis = self.make_analysis(observed, market="otc")
        _apply_inconsistency_veto(analysis, rising_series(), observed)
        self.assertFalse(analysis["approved"])
        self.assertIn(INCONSISTENCY_VETO_CODE, analysis["vetoes"])

    def test_forex_untouched(self):
        observed = self.observed_at()
        analysis = self.make_analysis(observed, market="forex")
        _apply_inconsistency_veto(analysis, rising_series(), observed)
        self.assertTrue(analysis["approved"])
        self.assertNotIn("inconsistency_veto", analysis)

    def test_already_unapproved_records_shadow_without_new_veto(self):
        observed = self.observed_at()
        analysis = self.make_analysis(observed, approved=False)
        analysis["vetoes"] = ["SCORE_BELOW_MINIMUM"]
        _apply_inconsistency_veto(analysis, rising_series(), observed)
        self.assertFalse(analysis["approved"])
        self.assertEqual(analysis["vetoes"], ["SCORE_BELOW_MINIMUM"])
        veto = analysis["inconsistency_veto"]
        self.assertTrue(veto["vetoed"])
        self.assertFalse(veto["would_have_been_approved"])
        self.assertFalse(veto["shadow"]["would_have_been_approved"])

    def test_forming_candle_never_triggers_veto(self):
        observed = self.observed_at()
        rows = rising_series()
        last = rows[-1]
        rows[-1] = candle(19, last["open"], last["close"] + 0.00040,
                          last["open"] - 0.00040, last["open"] + 0.00005)
        # A forming CALL marubozu in the current minute must be ignored:
        # only the last CLOSED candle counts.
        forming_start = BASE_EPOCH + 20 * 60
        rows.append({"timestamp": forming_start, "open": 0.647000,
                     "high": 0.647550, "low": 0.647000, "close": 0.647550,
                     "volume": 10})
        analysis = self.make_analysis(observed)
        _apply_inconsistency_veto(analysis, rows, observed)
        self.assertTrue(analysis["approved"])
        self.assertFalse(analysis["inconsistency_veto"]["vetoed"])


if __name__ == "__main__":
    unittest.main()
