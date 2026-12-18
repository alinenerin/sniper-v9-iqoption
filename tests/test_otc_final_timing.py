"""OTC final-timing provenance (2026-12-17 proof regression).

AUDUSD-OTC 78.2 PUT and GBPUSD-OTC 75.6 PUT were approved unanimously
but not actionable: FINAL_M1_TIMING_UNVERIFIED on all 10 OTC pairs.
OTC has no warm live-stream buffer, so final timing comes from the
direct per-symbol uncached lane, whose provider source string never
matched the actionability whitelist. Fresh direct timing must verify
under the canonical lane label; stale/missing-age timing must not.
"""
import unittest
from datetime import datetime, timezone

from scripts.generate_scan_report import (
    DIRECT_FINAL_SOURCE, _analysis_timing, _final_timing_verified,
    _finalize_signal_actionability, _iso,
)


class OtcFinalTimingTest(unittest.TestCase):
    def setUp(self):
        self.checked_at = datetime(2026, 12, 17, 19, 23, tzinfo=timezone.utc)

    def direct_payload(self, *, age=20.0, source="IQ_OPTION_HISTORICAL"):
        final_ts = self.checked_at.timestamp() - 60 - age
        return {
            "final_completed_timestamp": final_ts,
            "source": source, "status": "ok", "reason": None,
            "read_only": True, "cache_used": False,
            "closed_candle_age_seconds": age,
        }

    def otc_analysis(self, payload):
        fields = _analysis_timing(
            "otc", {}, [{"timestamp": self.checked_at.timestamp() - 600,
                         "close": 1.0}],
            self.checked_at, payload)
        return {
            "market": "otc", "symbol": "AUDUSD-OTC", "approved": True,
            "score": 78.2, "direction_confirmed": "PUT",
            "direction_votes": {"smc": "PUT", "xgboost": "PUT",
                                "m5_engine": "PUT"},
            "candle_timing": fields["candle_timing"],
            "m5_confirmation": {
                "confirmed": True, "reason": None,
                "latest_completed_candle_close_utc": _iso(
                    self.checked_at.timestamp() - 30),
                "execution_allowed": False,
            },
        }

    def test_fresh_direct_otc_timing_is_actionable(self):
        analysis = self.otc_analysis(self.direct_payload())
        self.assertEqual(analysis["candle_timing"]["source"],
                         DIRECT_FINAL_SOURCE)
        self.assertEqual(analysis["candle_timing"]["provider_source"],
                         "IQ_OPTION_HISTORICAL")
        _finalize_signal_actionability(analysis, self.checked_at)
        self.assertTrue(analysis["signal_actionable"],
                        analysis["actionability_reasons"])
        self.assertNotIn("FINAL_M1_TIMING_UNVERIFIED",
                         analysis["actionability_reasons"])

    def test_stale_direct_otc_timing_blocks(self):
        payload = self.direct_payload(age=91.0)
        self.assertFalse(_final_timing_verified(payload, 90))
        analysis = self.otc_analysis(payload)
        self.assertEqual(analysis["candle_timing"]["source"],
                         "analysis_snapshot")
        _finalize_signal_actionability(analysis, self.checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("FINAL_M1_TIMING_UNVERIFIED",
                      analysis["actionability_reasons"])

    def test_missing_age_direct_timing_is_unverified(self):
        payload = self.direct_payload()
        del payload["closed_candle_age_seconds"]
        self.assertFalse(_final_timing_verified(payload, 90))

    def test_cached_or_blocked_direct_timing_is_unverified(self):
        for mutation in ({"cache_used": True}, {"status": "blocked"},
                         {"reason": "GATEWAY_CACHE_USED"},
                         {"read_only": False}):
            payload = {**self.direct_payload(), **mutation}
            self.assertFalse(_final_timing_verified(payload, 90), mutation)


if __name__ == "__main__":
    unittest.main()
