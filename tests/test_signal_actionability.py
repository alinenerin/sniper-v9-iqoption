import unittest
from datetime import datetime, timedelta, timezone

from scripts.generate_scan_report import (
    _finalize_signal_actionability, _iso, _refresh_stale_candidates)


class SignalActionabilityTest(unittest.TestCase):
    def make_analysis(self, checked_at, *, m1_age=30, m5_age=30, approved=True,
                      direction="CALL", timing_source="READONLY_GATEWAY_DIRECT_PER_SYMBOL_NO_CACHE",
                      cache_used=False, m5_confirmed=True):
        m1_start = checked_at.timestamp() - 60 - m1_age
        m5_close = checked_at.timestamp() - m5_age
        return {
            "market": "binary",
            "symbol": "EURUSD",
            "approved": approved,
            "direction_confirmed": direction,
            "candle_timing": {
                "source": timing_source,
                "cache_used": cache_used,
                "last_candle_timestamp_utc": _iso(m1_start),
                # Age stamped at fetch/observation; actionability re-checks
                # the candle age at publication separately.
                "closed_candle_age_seconds": 30.0,
            },
            "m5_confirmation": {
                "confirmed": m5_confirmed,
                "reason": None if m5_confirmed else "M5_DIRECTION_NOT_CONFIRMED",
                "latest_completed_candle_close_utc": _iso(m5_close),
                "execution_allowed": False,
            },
        }

    def test_fresh_approved_consensus_gets_future_read_only_entry_window(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at)
        _finalize_signal_actionability(analysis, checked_at)
        self.assertTrue(analysis["signal_actionable"])
        self.assertEqual(analysis["actionability_reasons"], [])
        self.assertTrue(analysis["entry_timing"]["valid"])
        self.assertGreater(analysis["entry_timing"]["entry_timestamp"], checked_at.timestamp())
        self.assertTrue(5 <= analysis["entry_timing"]["exact_second"] <= 50)
        self.assertEqual(analysis["entry_timing"]["expiration_timeframe"], "M3")
        self.assertFalse(analysis["entry_timing"]["execution_allowed"])

    def test_stale_final_m1_timing_blocks_actionability(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m1_age=91)
        _finalize_signal_actionability(analysis, checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("FINAL_M1_CANDLE_STALE", analysis["actionability_reasons"])

    def test_missing_uncached_final_m1_source_blocks_actionability(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, timing_source="analysis_snapshot")
        _finalize_signal_actionability(analysis, checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("FINAL_M1_TIMING_UNVERIFIED", analysis["actionability_reasons"])

    def test_stale_m5_blocks_actionability(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m5_age=301)
        _finalize_signal_actionability(analysis, checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("M5_CLOSED_CANDLES_STALE_AT_PUBLICATION", analysis["actionability_reasons"])

    def test_unanimous_valid_signal_publishes_despite_m5_age(self):
        # 2026-12-17 incident shape: unanimous CALL, M5 closed 280s before
        # the check, entry planned ~150-210s ahead. Age at entry (<600s
        # validity) must not expire a signal fresh at publication.
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m5_age=280)
        analysis["direction_votes"] = {"smc": "CALL", "xgboost": "CALL",
                                       "m5_engine": "CALL"}
        analysis["score"] = 80.5
        _finalize_signal_actionability(analysis, checked_at)
        self.assertTrue(analysis["signal_actionable"], analysis["actionability_reasons"])
        self.assertLessEqual(
            analysis["m5_confirmation"]["confirmation_age_at_entry_seconds"], 600)

    def test_m5_confirmation_beyond_validity_at_entry_blocks(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m5_age=500)
        _finalize_signal_actionability(analysis, checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("M5_CONFIRMATION_EXPIRES_BEFORE_ENTRY", analysis["actionability_reasons"])

    def test_engine_unapproved_or_unconfirmed_direction_is_never_actionable(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        unapproved = self.make_analysis(checked_at, approved=False)
        _finalize_signal_actionability(unapproved, checked_at)
        self.assertFalse(unapproved["signal_actionable"])
        self.assertIn("OFFICIAL_ANALYSIS_NOT_APPROVED", unapproved["actionability_reasons"])
        neutral = self.make_analysis(checked_at, direction="NEUTRAL")
        _finalize_signal_actionability(neutral, checked_at)
        self.assertFalse(neutral["signal_actionable"])
        self.assertIn("DIRECTION_UNCONFIRMED", neutral["actionability_reasons"])

    def test_fresh_live_buffer_timing_is_verified(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(
            checked_at, timing_source="IQ_OPTION_DIRECT_LIVE_STREAM_BUFFER",
            cache_used=True)
        analysis["candle_timing"].update({
            "stream_fresh": True, "stream_update_age_seconds": 2.0,
            "closed_candle_age_seconds": 30.0,
        })
        _finalize_signal_actionability(analysis, checked_at)
        self.assertTrue(analysis["signal_actionable"], analysis["actionability_reasons"])

    def test_stale_live_buffer_timing_blocks_actionability(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(
            checked_at, timing_source="IQ_OPTION_DIRECT_LIVE_STREAM_BUFFER",
            cache_used=True)
        analysis["candle_timing"].update({
            "stream_fresh": True, "stream_update_age_seconds": 120.0,
            "closed_candle_age_seconds": 30.0,
        })
        _finalize_signal_actionability(analysis, checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("FINAL_M1_TIMING_UNVERIFIED", analysis["actionability_reasons"])

    def test_queue_aged_candidate_refreshes_fresh_at_publication(self):
        # 2026-12-19 OTC shape: approved candidate whose final M1 was fresh
        # when fetched serially for all symbols, but aged past 90s during
        # queue+analysis. One fresh per-symbol fetch at publication must
        # restore actionability without loosening the 90s ceiling.
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m1_age=150)
        analysis["market"] = "otc"
        analysis["symbol"] = "USDCAD-OTC"
        _finalize_signal_actionability(analysis, checked_at)
        self.assertIn("FINAL_M1_CANDLE_STALE", analysis["actionability_reasons"])

        def fresh_fetch(symbol):
            self.assertEqual(symbol, "USDCAD-OTC")
            return {"final_completed_timestamp": checked_at.timestamp() - 90,
                    "observed_timestamp": checked_at.timestamp(),
                    "closed_candle_age_seconds": 30.0,
                    "provider_source": "IQ_OPTION_HISTORICAL"}

        _refresh_stale_candidates([analysis], fetch=fresh_fetch,
                                  now_fn=lambda: checked_at)
        self.assertTrue(analysis["signal_actionable"], analysis["actionability_reasons"])
        self.assertTrue(analysis["candle_timing"]["candidate_refresh"]["refreshed"])

    def test_truly_stale_refresh_stays_blocked(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m1_age=150)
        _finalize_signal_actionability(analysis, checked_at)
        _refresh_stale_candidates(
            [analysis],
            fetch=lambda symbol: {"final_completed_timestamp": checked_at.timestamp() - 300,
                                  "observed_timestamp": checked_at.timestamp(),
                                  "closed_candle_age_seconds": 240.0,
                                  "provider_source": None},
            now_fn=lambda: checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("FINAL_M1_CANDLE_STALE", analysis["actionability_reasons"])
        self.assertFalse(analysis["candle_timing"]["candidate_refresh"]["refreshed"])

    def test_failed_refresh_stays_blocked(self):
        checked_at = datetime(2026, 10, 13, 11, 0, tzinfo=timezone.utc)
        analysis = self.make_analysis(checked_at, m1_age=150)
        _finalize_signal_actionability(analysis, checked_at)
        _refresh_stale_candidates([analysis], fetch=lambda symbol: None,
                                  now_fn=lambda: checked_at)
        self.assertFalse(analysis["signal_actionable"])
        self.assertIn("FINAL_M1_CANDLE_STALE", analysis["actionability_reasons"])


if __name__ == "__main__":
    unittest.main()
