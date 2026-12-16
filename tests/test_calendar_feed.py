"""Offline tests for the economic-calendar feed client + news gate."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.calendar_feed import fetch_calendar_events, parse_feed
from core.economic_calendar import evaluate_calendar_risk

AT = datetime(2026, 12, 16, 13, 30, tzinfo=timezone.utc)  # 08:30 -05:00
FIXTURE = [
    {"title": "Retail Sales m/m", "country": "USD",
     "date": "2026-12-16T08:30:00-05:00", "impact": "High",
     "forecast": "0.0%", "previous": "0.2%"},
    {"title": "German ZEW", "country": "EUR",
     "date": "2026-12-16T05:00:00-05:00", "impact": "Low",
     "forecast": "23.3", "previous": "26.5"},
    {"title": "Broken row", "country": "USD", "date": "not-a-date",
     "impact": "High"},
    {"title": "", "country": "USD", "date": "2026-12-16T08:30:00-05:00",
     "impact": "High"},
]


class ParseAndGateTests(unittest.TestCase):
    def test_parse_normalizes_timezone_and_skips_bad_rows(self):
        events = parse_feed(FIXTURE)
        self.assertEqual(len(events), 2)
        usd = events[0]
        self.assertEqual(usd["currency"], "USD")
        self.assertEqual(usd["impact"], "HIGH")
        self.assertEqual(usd["time_utc"], "2026-12-16T13:30:00+00:00")
        self.assertEqual(usd["forecast"], "0.0%")
        self.assertEqual(usd["previous"], "0.2%")
        self.assertEqual(parse_feed({"not": "a list"}), [])
        self.assertEqual(parse_feed(None), [])

    def test_high_event_inside_window_blocks_pair_currency(self):
        events = parse_feed(FIXTURE)
        risk = evaluate_calendar_risk(events, "EURUSD", at=AT)
        self.assertEqual(risk["status"], "ok")
        self.assertTrue(risk["in_risk_window"])
        self.assertEqual(risk["nearest_event"]["title"], "Retail Sales m/m")
        # 20 minutes before the event: still inside 30min protection.
        before = evaluate_calendar_risk(
            events, "GBPUSD",
            at=datetime(2026, 12, 16, 13, 10, tzinfo=timezone.utc))
        self.assertTrue(before["in_risk_window"])
        # 11 minutes after: outside the 10min tail.
        after = evaluate_calendar_risk(
            events, "EURUSD",
            at=datetime(2026, 12, 16, 13, 41, tzinfo=timezone.utc))
        self.assertFalse(after["in_risk_window"])

    def test_other_currency_and_low_impact_do_not_block(self):
        events = parse_feed(FIXTURE)
        # USD HIGH event does not block EURGBP; EUR event is Low.
        risk = evaluate_calendar_risk(events, "EURGBP", at=AT)
        self.assertFalse(risk["in_risk_window"])
        self.assertEqual(risk["events_considered"], 0)

    def test_configurable_window(self):
        events = parse_feed(FIXTURE)
        at = datetime(2026, 12, 16, 12, 50, tzinfo=timezone.utc)  # -40min
        self.assertFalse(evaluate_calendar_risk(
            events, "EURUSD", at=at)["in_risk_window"])
        self.assertTrue(evaluate_calendar_risk(
            events, "EURUSD", at=at, before_minutes=45)["in_risk_window"])

    def test_no_events_is_unknown_never_safe(self):
        for empty in (None, []):
            risk = evaluate_calendar_risk(empty, "EURUSD", at=AT)
            self.assertEqual(risk["status"], "calendar_unavailable")
            self.assertIsNone(risk["in_risk_window"])


class FetchTests(unittest.TestCase):
    def _cache(self):
        return Path(tempfile.mkdtemp()) / "cal.json"

    def test_fetch_parses_and_caches_for_ttl(self):
        calls = []

        def fetcher(url, timeout):
            calls.append(url)
            return json.dumps(FIXTURE).encode()

        cache = self._cache()
        first = fetch_calendar_events(cache_path=cache, fetcher=fetcher,
                                      now=1_000_000.0, backoff_seconds=0)
        self.assertEqual(first["status"], "ok")
        self.assertFalse(first["from_cache"])
        self.assertEqual(len(first["events"]), 2)
        second = fetch_calendar_events(cache_path=cache, fetcher=fetcher,
                                       now=1_000_000.0 + 1800,
                                       backoff_seconds=0)
        self.assertTrue(second["from_cache"])
        self.assertEqual(len(calls), 1)  # feed hit at most once per TTL
        third = fetch_calendar_events(cache_path=cache, fetcher=fetcher,
                                      now=1_000_000.0 + 3601,
                                      backoff_seconds=0)
        self.assertFalse(third["from_cache"])
        self.assertEqual(len(calls), 2)

    def test_broken_feed_is_unavailable_not_invented(self):
        def fetcher(url, timeout):
            return b"<html>not json</html>"

        result = fetch_calendar_events(cache_path=self._cache(),
                                       fetcher=fetcher, retries=1,
                                       backoff_seconds=0)
        self.assertEqual(result["status"], "calendar_unavailable")
        self.assertEqual(result["events"], [])
        self.assertIn("CALENDAR_FEED_UNAVAILABLE", result["reason"])

    def test_network_failure_retries_then_unavailable(self):
        calls = []

        def fetcher(url, timeout):
            calls.append(1)
            raise TimeoutError("slow")

        result = fetch_calendar_events(cache_path=self._cache(),
                                       fetcher=fetcher, retries=2,
                                       backoff_seconds=0)
        self.assertEqual(result["status"], "calendar_unavailable")
        self.assertEqual(len(calls), 3)
        self.assertFalse(result["execution_allowed"])


if __name__ == "__main__":
    unittest.main()
