import unittest

from scripts.scan_issue_summary import build_issue_summary


class ScanIssueSummaryTest(unittest.TestCase):
    def test_blocked_pair_shows_score_votes_and_deduplicated_reasons(self):
        report = {
            "mode": "read_only",
            "execution_allowed": False,
            "timestamp_utc": "2026-12-16T12:43:06+00:00",
            "binary": {"status": "completed", "analyses": [{
                "symbol": "GBPJPY",
                "score": 81.4,
                "approved": False,
                "signal_actionable": False,
                "direction_confirmed": "NEUTRAL",
                "direction_votes": {"smc": "CALL", "xgboost": None, "m5_engine": "PUT"},
                "vetoes": ["DIRECTION_UNCONFIRMED",
                           "AGENT_CONSENSUS_INCOMPLETE:darts,timesfm,xgboost"],
                "actionability_reasons": ["OFFICIAL_ANALYSIS_NOT_APPROVED",
                                          "DIRECTION_UNCONFIRMED"],
                "components": {
                    "xgboost": {"status": "blocked",
                                "reason": "XGBOOST_INFERENCE_UNAVAILABLE"},
                    "finbert": {"status": "blocked",
                                "reason": "FREE_NEWS_SOURCES_UNAVAILABLE"},
                    "smc": {"status": "inference_ok"},
                },
            }]},
            "forex": {"status": "not_requested", "analyses": []},
        }
        summary = build_issue_summary(report, run_url="https://example.invalid/run/1")
        self.assertIn("## Resultado do Scan (somente leitura)", summary)
        self.assertIn("| GBPJPY | 81.4 | NEUTRAL | CALL/—/PUT | não | não |", summary)
        self.assertIn("AGENT_CONSENSUS_INCOMPLETE:darts,timesfm,xgboost", summary)
        self.assertIn("finbert: FREE_NEWS_SOURCES_UNAVAILABLE (consultivo)", summary)
        # Same fact in vetoes + actionability_reasons appears only once.
        self.assertEqual(summary.count("DIRECTION_UNCONFIRMED"), 1)
        self.assertIn("Execução: https://example.invalid/run/1", summary)

    def test_actionable_official_signal_block_comes_first(self):
        official = (
            "🏛️ MUSE TRADING· SINAL OFICIAL\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💵 PAR DE MOEDA: AUDJPY\n"
            "🕒 Vela de formação: 17:40 | ⏱️ Melhor entrada: 17:40:18\n"
            "💡 Operação: PUT (Venda)\n"
            "⏳ Expiração: M3 → Fechamento: 17:43:00"
        )
        report = {
            "mode": "read_only",
            "execution_allowed": False,
            "timestamp_utc": "2026-12-16T20:39:00+00:00",
            "binary": {"status": "completed", "analyses": [{
                "symbol": "AUDJPY",
                "score": 88.0,
                "approved": True,
                "signal_actionable": True,
                "direction_confirmed": "PUT",
                "direction_votes": {"smc": "PUT", "xgboost": "PUT", "m5_engine": "PUT"},
                "vetoes": [],
                "actionability_reasons": [],
                "components": {},
                "user_message": official,
            }]},
        }
        summary = build_issue_summary(report)
        self.assertLess(summary.index("SINAL OFICIAL"), summary.index("**Modo:**"))
        self.assertIn("| AUDJPY | 88.0 | PUT | PUT/PUT/PUT | sim | sim |", summary)
        self.assertNotIn("Motivos por par", summary)

    def test_empty_or_missing_report_never_raises(self):
        for report in (None, {}, {"binary": None}, {"binary": {"analyses": "x"}}):
            summary = build_issue_summary(report)
            self.assertIn("## Resultado do Scan (somente leitura)", summary)


if __name__ == "__main__":
    unittest.main()
