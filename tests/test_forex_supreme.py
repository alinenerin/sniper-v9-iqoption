import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from core.forex_supreme import (aggregate_candles, build_trade_plan,
                                check_session, evaluate_forex_supreme,
                                pip_size, rank_forex)
from core.risk_rules import evaluate_forex_weekly, evaluate_risk_rules

# Wednesday 2026-12-16 14:00 UTC = 11:00 BRT -> NY session, outside
# warm-up (09:00-09:30) and Safety Hour (16:00-17:00).
NOW = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)
EVENTS = [{"time_utc": (NOW + timedelta(hours=5)).isoformat(),
           "impact": "HIGH", "currency": "USD", "title": "later"}]


def rising(n, start=1.1000, step=0.0002):
    rows, price = [], start
    for i in range(n):
        rows.append({"open": price, "high": price + step, "low": price - step / 2,
                     "close": price + step, "timestamp": 1_700_000_000 + i * 60})
        price += step
    return rows


class ForexSupremeTests(unittest.TestCase):
    def test_session_warmup_safety_weekend(self):
        self.assertTrue(check_session(NOW)["valid"])
        warmup = datetime(2026, 12, 16, 7, 10, tzinfo=timezone.utc)  # 04:10 BRT London warm-up
        self.assertIn("WARMUP", check_session(warmup)["reason"])
        safety = datetime(2026, 12, 16, 19, 30, tzinfo=timezone.utc)  # 16:30 BRT
        self.assertEqual(check_session(safety)["reason"], "SAFETY_HOUR")
        saturday = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
        self.assertFalse(check_session(saturday)["valid"])

    def test_aggregation_m15_h1_drops_incomplete(self):
        m5 = rising(37)
        self.assertEqual(len(aggregate_candles(m5, 3)), 12)   # M15
        self.assertEqual(len(aggregate_candles(m5, 12)), 3)   # H1
        agg = aggregate_candles(m5, 3)[0]
        self.assertEqual(agg["open"], m5[0]["open"])
        self.assertEqual(agg["close"], m5[2]["close"])

    def test_plan_stop_tp_pip_risk_jpy(self):
        plan = build_trade_plan("EURUSD", "BUY", rising(80), capital=1000, risk_pct=1.0)
        self.assertLess(plan["stop"], plan["entry_reference"])
        self.assertGreater(plan["tp1"], plan["entry_reference"])
        self.assertGreater(plan["tp2_r"], plan["tp1_r"])
        self.assertEqual(plan["risk_amount"], 10.0)
        self.assertAlmostEqual(plan["lots"] * plan["stop_pips"] * 10, 10.0, delta=0.2)
        self.assertEqual(pip_size("USDJPY"), 0.01)
        self.assertEqual(pip_size("EURUSD"), 0.0001)

    def test_weekly_management(self):
        monday = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
        hist = [{"timestamp": monday.timestamp(), "outcome": "loss", "pnl_usd": -10},
                {"timestamp": (monday + timedelta(days=1)).timestamp(),
                 "outcome": "loss", "pnl_usd": -10}]
        weekly = evaluate_forex_weekly(hist, at=NOW)
        self.assertFalse(weekly["allowed"])
        self.assertIn("FOREX_WEEKLY_LOSS_LIMIT_STOP_AND_REVIEW", weekly["reasons"])
        today = [{"timestamp": NOW.timestamp() - 3600, "outcome": "win", "pnl_usd": 40}]
        self.assertFalse(evaluate_forex_weekly(today, at=NOW)["allowed"])

    def _analysis(self, score=92):
        return {"symbol": "EURUSD", "score": score, "direction": "CALL",
                "vetoes": [], "anomaly_score": 10, "components": {}}

    def test_approved_setup_and_signal_format(self):
        result = evaluate_forex_supreme(self._analysis(), rising(1000), rising(300, step=0.001),
                                        at=NOW, events=EVENTS, history=[])
        self.assertTrue(result["approved"], result["reasons"])
        self.assertIn("FOREX SUPREME", result["user_message"])
        self.assertIn("Stop:", result["user_message"])
        self.assertIn("zero Gale", result["user_message"])
        self.assertFalse(result["execution_allowed"])

    def test_score_below_90_waits_binary_threshold_untouched(self):
        result = evaluate_forex_supreme(self._analysis(score=80), rising(1000),
                                        rising(300, step=0.001), at=NOW,
                                        events=EVENTS, history=[])
        self.assertFalse(result["approved"])
        self.assertIn("AGUARDAR", result["user_message"])
        self.assertTrue(any("FOREX_SCORE_BELOW_90" in r for r in result["reasons"]))

    def test_no_calendar_feed_blocks_by_default(self):
        result = evaluate_forex_supreme(self._analysis(), rising(1000),
                                        rising(300, step=0.001), at=NOW,
                                        events=None, history=[])
        self.assertFalse(result["approved"])
        self.assertIn("NEWS_CALENDAR_UNAVAILABLE_AGUARDAR", result["reasons"])
        with patch.dict(os.environ, {"FOREX_NEWS_GATE": "advisory"}):
            advisory = evaluate_forex_supreme(self._analysis(), rising(1000),
                                              rising(300, step=0.001), at=NOW,
                                              events=None, history=[])
        self.assertTrue(advisory["approved"], advisory["reasons"])

    def test_insufficient_history_fail_closed(self):
        result = evaluate_forex_supreme(self._analysis(), rising(30), rising(10),
                                        at=NOW, events=EVENTS, history=[])
        self.assertFalse(result["approved"])
        self.assertIn("H1_M15_TREND_CONFLICT_OR_INSUFFICIENT", result["reasons"])

    def test_ranking_main_pairs_best_only_approved(self):
        analyses = [
            {"symbol": "EURUSD", "score": 92,
             "forex_supreme": {"approved": True, "direction": "BUY", "decision": "SETUP_FORTE"}},
            {"symbol": "GBPUSD", "score": 95,
             "forex_supreme": {"approved": False, "direction": "SELL", "decision": "AGUARDAR"}},
            {"symbol": "EURJPY", "score": 99, "forex_supreme": {"approved": True}},
        ]
        ranked = rank_forex(analyses)
        self.assertEqual([r["symbol"] for r in ranked["ranking"]], ["GBPUSD", "EURUSD"])
        self.assertEqual(ranked["best_setup"], "EURUSD")

    def test_binary_risk_rules_unchanged(self):
        result = evaluate_risk_rules([], "EURUSD", at=NOW)
        self.assertTrue(result["allowed"])
        self.assertEqual(result["daily_loss_limit"], 4)


if __name__ == "__main__":
    unittest.main()
