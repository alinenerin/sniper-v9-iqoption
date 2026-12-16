"""Advisory economic-calendar risk windows (30min before / 10min after)."""
import unittest
from datetime import datetime, timedelta, timezone

from core.economic_calendar import evaluate_calendar_risk

EVENT_AT = datetime(2026, 12, 16, 13, 30, tzinfo=timezone.utc)
EVENTS = [{"time_utc": EVENT_AT.isoformat(), "impact": "HIGH",
           "currency": "USD", "title": "CPI"}]


class EconomicCalendarTest(unittest.TestCase):
    def test_inside_window_before_event(self):
        result = evaluate_calendar_risk(
            EVENTS, "EURUSD", at=EVENT_AT - timedelta(minutes=20))
        self.assertTrue(result["in_risk_window"])
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["affects_approval"])

    def test_inside_window_after_event(self):
        result = evaluate_calendar_risk(
            EVENTS, "USDJPY", at=EVENT_AT + timedelta(minutes=9))
        self.assertTrue(result["in_risk_window"])

    def test_outside_window_both_sides(self):
        before = evaluate_calendar_risk(
            EVENTS, "EURUSD", at=EVENT_AT - timedelta(minutes=31))
        after = evaluate_calendar_risk(
            EVENTS, "EURUSD", at=EVENT_AT + timedelta(minutes=11))
        self.assertFalse(before["in_risk_window"])
        self.assertFalse(after["in_risk_window"])

    def test_window_edges_are_inclusive(self):
        self.assertTrue(evaluate_calendar_risk(
            EVENTS, "EURUSD", at=EVENT_AT - timedelta(minutes=30)
        )["in_risk_window"])
        self.assertTrue(evaluate_calendar_risk(
            EVENTS, "EURUSD", at=EVENT_AT + timedelta(minutes=10)
        )["in_risk_window"])

    def test_low_impact_ignored(self):
        events = [{"time_utc": EVENT_AT.isoformat(), "impact": "LOW",
                   "currency": "USD"}]
        result = evaluate_calendar_risk(events, "EURUSD", at=EVENT_AT)
        self.assertFalse(result["in_risk_window"])
        self.assertEqual(result["events_considered"], 0)

    def test_other_currency_ignored(self):
        result = evaluate_calendar_risk(EVENTS, "EURGBP", at=EVENT_AT)
        self.assertFalse(result["in_risk_window"])
        self.assertEqual(result["currencies"], ["EUR", "GBP"])

    def test_no_events_is_unavailable_not_safe(self):
        result = evaluate_calendar_risk(None, "EURUSD", at=EVENT_AT)
        self.assertEqual(result["status"], "calendar_unavailable")
        self.assertIsNone(result["in_risk_window"])
        self.assertFalse(result["execution_allowed"])


if __name__ == "__main__":
    unittest.main()
