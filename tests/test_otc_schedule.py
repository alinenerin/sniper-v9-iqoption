import unittest
from datetime import datetime, timezone

from core.market_schedule import is_otc_time, market_for_datetime
from scripts.fast_watch import evaluate_otc
from scripts.scan_issue_summary import build_issue_summary

NOW = 1_800_000_000.0  # instante fixo p/ fixtures


def stamped(n, interval, end_close, start=1.0, step=0.001):
    rows, price = [], start
    first_open = end_close - n * interval
    for i in range(n):
        rows.append({"timestamp": first_open + i * interval, "open": price,
                     "high": price + step, "low": price, "close": price + step})
        price += step
    return rows


def fresh_fetch(symbol, interval, count):
    if interval == 60:
        return stamped(260, 60, NOW - 30)          # fechou há 30s
    return stamped(60, 300, NOW - 60, step=0.005)  # fechou há 60s


class MarketScheduleTest(unittest.TestCase):
    def test_weekday_1559_real(self):
        # 2026-12-16 é quarta-feira
        decision = market_for_datetime(datetime(2026, 12, 16, 15, 59))
        self.assertEqual(decision["market"], "unified")
        self.assertFalse(decision["otc_only"])

    def test_weekday_1600_otc(self):
        decision = market_for_datetime(datetime(2026, 12, 16, 16, 0))
        self.assertEqual(decision["market"], "otc")
        self.assertTrue(decision["otc_only"])
        self.assertEqual(decision["reason"], "WEEKDAY_FROM_16H_OTC")

    def test_saturday_otc_all_day(self):
        # 2026-12-19 é sábado; 2026-12-20 domingo
        for day in (19, 20):
            for hour in (0, 8, 15, 23):
                self.assertTrue(is_otc_time(datetime(2026, 12, day, hour, 0)))

    def test_monday_0800_real(self):
        # 2026-12-21 é segunda-feira
        decision = market_for_datetime(datetime(2026, 12, 21, 8, 0))
        self.assertEqual(decision["market"], "unified")
        self.assertFalse(decision["otc_only"])

    def test_aware_utc_converted_to_sao_paulo(self):
        # 19:00 UTC = 16:00 em São Paulo (UTC-3)
        moment = datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc)
        self.assertTrue(is_otc_time(moment))
        moment = datetime(2026, 12, 16, 18, 59, tzinfo=timezone.utc)
        self.assertFalse(is_otc_time(moment))


class FastWatchOtcTest(unittest.TestCase):
    def test_otc_candidate_via_direct_route(self):
        result = evaluate_otc(fetch=fresh_fetch, symbols=("EURUSD-OTC",), now=NOW)
        self.assertEqual(result["market"], "otc")
        self.assertEqual(result["market_label"], "OTC")
        self.assertTrue(result["has_candidate"])
        self.assertEqual(result["candidates"][0]["symbol"], "EURUSD-OTC")
        self.assertEqual(result["candidates"][0]["direction"], "CALL")
        self.assertGreaterEqual(result["candidates"][0]["fast_score"], 70)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["execution_allowed"])

    def test_otc_stale_fail_closed(self):
        def stale(symbol, interval, count):
            rows = fresh_fetch(symbol, interval, count)
            for row in rows:
                row["timestamp"] -= 3600
            return rows
        result = evaluate_otc(fetch=stale, symbols=("EURUSD-OTC",), now=NOW)
        self.assertFalse(result["has_candidate"])
        self.assertTrue(result["pairs"][0]["blocked"])
        self.assertIn("M1_STALE", result["pairs"][0]["errors"])

    def test_otc_insufficient_and_fetch_failure_fail_closed(self):
        result = evaluate_otc(fetch=lambda s, i, c: [], symbols=("EURUSD-OTC",), now=NOW)
        self.assertFalse(result["has_candidate"])
        self.assertTrue(result["pairs"][0]["blocked"])

        def boom(symbol, interval, count):
            raise RuntimeError("gateway down")
        result = evaluate_otc(fetch=boom, symbols=("EURUSD-OTC",), now=NOW)
        self.assertFalse(result["has_candidate"])
        self.assertTrue(result["pairs"][0]["blocked"])


class OtcLabelTest(unittest.TestCase):
    def test_summary_labels_otc_book(self):
        report = {
            "mode": "read_only", "execution_allowed": False,
            "timestamp_utc": "2026-12-16T19:30:00+00:00",
            "inputs": {"otc_only": True, "include_otc": False},
            "binary": {"status": "completed", "market_label": "OTC", "analyses": [
                {"symbol": "EURUSD-OTC", "market": "otc", "score": 80.0,
                 "direction_confirmed": "CALL", "approved": False,
                 "signal_actionable": False}]},
            "forex": {"status": "not_requested", "analyses": []},
        }
        summary = build_issue_summary(report)
        self.assertIn("**Mercado:** OTC", summary)
        self.assertIn("### BINARY — OTC", summary)

    def test_summary_labels_real_book(self):
        report = {
            "mode": "read_only", "execution_allowed": False,
            "timestamp_utc": "2026-12-16T15:30:00+00:00",
            "inputs": {"otc_only": False, "include_otc": False},
            "binary": {"status": "completed", "analyses": [
                {"symbol": "EURUSD", "market": "binary", "score": 70.0,
                 "direction_confirmed": "CALL", "approved": False,
                 "signal_actionable": False}]},
            "forex": {"status": "completed", "analyses": []},
        }
        summary = build_issue_summary(report)
        self.assertIn("**Mercado:** REAL", summary)
        self.assertNotIn("BINARY — OTC", summary)


if __name__ == "__main__":
    unittest.main()
