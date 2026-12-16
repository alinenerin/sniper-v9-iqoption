"""Hypothetical risk rules for outcome tracking (no execution)."""
import unittest
from datetime import datetime, timedelta, timezone

from core.risk_rules import evaluate_risk_rules

BASE = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def outcome(minutes, symbol="EURUSD", result="loss"):
    return {"timestamp": (BASE + timedelta(minutes=minutes)).isoformat(),
            "symbol": symbol, "outcome": result}


class RiskRulesTest(unittest.TestCase):
    def test_empty_history_allows(self):
        result = evaluate_risk_rules([], "EURUSD", at=BASE)
        self.assertTrue(result["allowed"])
        self.assertFalse(result["execution_allowed"])
        self.assertFalse(result["affects_approval"])

    def test_daily_stop_after_four_losses(self):
        history = [outcome(m, symbol=f"PAIR{m}") for m in (0, 10, 20, 30)]
        result = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(hours=2))
        self.assertFalse(result["allowed"])
        self.assertIn("DAILY_LOSS_LIMIT_REACHED", result["reasons"])
        self.assertEqual(result["daily_losses"], 4)

    def test_daily_stop_resets_next_day(self):
        history = [outcome(m, symbol=f"PAIR{m}") for m in (0, 10, 20, 30)]
        result = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(days=1))
        self.assertTrue(result["allowed"])

    def test_pause_after_three_consecutive_losses(self):
        history = [outcome(m, symbol=f"PAIR{m}") for m in (0, 10, 20)]
        during = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(minutes=35))
        self.assertFalse(during["allowed"])
        self.assertIn("CONSECUTIVE_LOSS_PAUSE", during["reasons"])
        after = evaluate_risk_rules(history, "EURUSD",
                                    at=BASE + timedelta(minutes=51))
        self.assertNotIn("CONSECUTIVE_LOSS_PAUSE", after["reasons"])

    def test_win_breaks_consecutive_streak(self):
        history = [outcome(0, "A"), outcome(10, "B"),
                   outcome(20, "C", "win"), outcome(30, "D")]
        result = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(minutes=35))
        self.assertNotIn("CONSECUTIVE_LOSS_PAUSE", result["reasons"])

    def test_pair_cooldown_120_seconds(self):
        history = [outcome(0, "EURUSD", "win")]
        during = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(seconds=60))
        self.assertIn("PAIR_COOLDOWN_ACTIVE", during["reasons"])
        other_pair = evaluate_risk_rules(history, "GBPUSD",
                                         at=BASE + timedelta(seconds=60))
        self.assertNotIn("PAIR_COOLDOWN_ACTIVE", other_pair["reasons"])
        after = evaluate_risk_rules(history, "EURUSD",
                                    at=BASE + timedelta(seconds=121))
        self.assertNotIn("PAIR_COOLDOWN_ACTIVE", after["reasons"])

    def test_one_open_position_at_a_time(self):
        history = [outcome(0, "GBPUSD", "win")]
        result = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(seconds=60))
        self.assertIn("POSITION_ALREADY_OPEN", result["reasons"])
        closed = evaluate_risk_rules(history, "EURUSD",
                                     at=BASE + timedelta(seconds=181))
        self.assertNotIn("POSITION_ALREADY_OPEN", closed["reasons"])


if __name__ == "__main__":
    unittest.main()
