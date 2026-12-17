"""Never deliver an expired signal: binary, OTC and Forex."""
import os
import unittest
from unittest.mock import patch

from core.signal_validity import (EXPIRED_REASON, delivery_check,
                                  min_lead_seconds,
                                  publication_margin_seconds)
from engines.binary.sniper_timing import plan_official_entry
from scripts.scan_issue_summary import build_issue_summary
from scripts.signal_reporting import enforce_delivery_validity

NOW = 1800000000.0


def binary_item(market="binary", entry=NOW + 180, symbol="EURGBP"):
    return {"market": market, "symbol": symbol, "approved": True,
            "signal_actionable": True, "direction_confirmed": "PUT",
            "score": 77.8, "actionability_reasons": [],
            "entry_timing": {"entry_timestamp": entry, "valid": True},
            "user_message": "🏛️ MUSE TRADING· SINAL OFICIAL\nPAR: " + symbol}


class LeadPlanningTest(unittest.TestCase):
    def test_entry_lead_at_least_150_by_default(self):
        for offset in (0, 17, 42, 59):
            plan = plan_official_entry(epoch=NOW + offset, direction="PUT",
                                       score=77.8, momentum_aligned=True,
                                       stream_age_seconds=2)
            self.assertGreaterEqual(plan["lead_time_seconds"], 150)
            self.assertLess(plan["lead_time_seconds"], 210)
            self.assertTrue(plan["valid"])
            self.assertEqual(plan["expiry_timestamp"] - plan["formation_timestamp"], 180)

    def test_env_cannot_lower_lead_below_120(self):
        with patch.dict(os.environ, {"SIGNAL_MIN_LEAD_SECONDS": "10",
                                     "SIGNAL_PUBLICATION_MARGIN_SECONDS": "1"}):
            self.assertEqual(min_lead_seconds(), 120.0)
            self.assertEqual(publication_margin_seconds(), 60.0)


class DeliveryValidityTest(unittest.TestCase):
    def test_past_entry_blocked(self):
        item = binary_item(entry=NOW - 30)
        enforce_delivery_validity([item], now_epoch=NOW)
        self.assertFalse(item["signal_actionable"])
        self.assertEqual(item["timing_status"], "EXPIRED")
        self.assertIn(EXPIRED_REASON, item["actionability_reasons"])
        self.assertIn("EXPIRADO", item["user_message"])
        self.assertNotIn("SINAL OFICIAL", item["user_message"])

    def test_insufficient_margin_blocked(self):
        # Entry inside the 90s publication margin must not publish.
        item = binary_item(entry=NOW + 60)
        enforce_delivery_validity([item], now_epoch=NOW)
        self.assertFalse(item["signal_actionable"])
        self.assertIn(EXPIRED_REASON, item["actionability_reasons"])

    def test_sufficient_margin_publishes(self):
        item = binary_item(entry=NOW + 150)
        enforce_delivery_validity([item], now_epoch=NOW)
        self.assertTrue(item["signal_actionable"])
        self.assertIn("SINAL OFICIAL", item["user_message"])

    def test_otc_expired_blocked(self):
        item = binary_item(market="otc", entry=NOW + 30, symbol="EURUSD-OTC")
        enforce_delivery_validity([item], now_epoch=NOW)
        self.assertFalse(item["signal_actionable"])
        self.assertEqual(item["timing_status"], "EXPIRED")

    def test_missing_entry_timestamp_fails_closed(self):
        item = binary_item()
        item["entry_timing"] = {}
        enforce_delivery_validity([item], now_epoch=NOW)
        self.assertFalse(item["signal_actionable"])

    def test_forex_expired_setup_becomes_aguardar(self):
        item = {"market": "forex", "symbol": "EURUSD", "approved": True,
                "signal_actionable": False, "direction_confirmed": "CALL",
                "score": 92.0, "actionability_reasons": [],
                "forex_supreme": {"approved": True, "decision": "SETUP_FORTE",
                                  "direction": "BUY", "score": 92.0,
                                  "valid_until_epoch": NOW + 60,
                                  "plan": {"entry_reference": 1.085},
                                  "reasons": []}}
        enforce_delivery_validity([item], now_epoch=NOW)
        supreme = item["forex_supreme"]
        self.assertFalse(supreme["approved"])
        self.assertEqual(supreme["decision"], "AGUARDAR")
        self.assertIn(EXPIRED_REASON, supreme["reasons"])
        self.assertIsNone(supreme["plan"])
        self.assertFalse(item["approved"])

    def test_forex_valid_setup_kept(self):
        item = {"market": "forex", "symbol": "EURUSD", "approved": True,
                "signal_actionable": False, "direction_confirmed": "CALL",
                "score": 92.0, "actionability_reasons": [],
                "forex_supreme": {"approved": True, "decision": "SETUP_FORTE",
                                  "valid_until_epoch": NOW + 900,
                                  "plan": {"entry_reference": 1.085},
                                  "reasons": []}}
        enforce_delivery_validity([item], now_epoch=NOW)
        self.assertTrue(item["forex_supreme"]["approved"])

    def test_delivery_check_unknown_deadline_invalid(self):
        self.assertFalse(delivery_check(None, NOW)["valid"])


class SummaryPublicationTest(unittest.TestCase):
    def test_summary_never_shows_expired_official_and_labels_it(self):
        item = binary_item(entry=NOW + 60)
        item.update({"direction_votes": {"smc": "PUT", "xgboost": "PUT",
                                         "m5_engine": "PUT"},
                     "vetoes": [], "components": {}})
        report = {"mode": "read_only", "execution_allowed": False,
                  "timestamp_utc": "2027-01-15T08:00:00+00:00",
                  "binary": {"status": "completed", "analyses": [item]},
                  "forex": {"status": "not_requested", "analyses": []}}
        summary = build_issue_summary(report, now_epoch=NOW)
        self.assertNotIn("SINAL OFICIAL", summary)
        self.assertIn("Sinal expirado EURGBP", summary)
        self.assertIn(EXPIRED_REASON, summary)
        self.assertIn("Idade do relatório na publicação", summary)
        self.assertIn("| EURGBP | 77.8 | PUT | PUT/PUT/PUT | sim | não |", summary)


if __name__ == "__main__":
    unittest.main()
