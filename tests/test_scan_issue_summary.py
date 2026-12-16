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
                "entry_timing": {"entry_timestamp": 1800000180.0},
                "user_message": official,
            }]},
        }
        summary = build_issue_summary(report, now_epoch=1800000000.0)
        self.assertLess(summary.index("SINAL OFICIAL"), summary.index("**Modo:**"))
        self.assertIn("| AUDJPY | 88.0 | PUT | PUT/PUT/PUT | sim | sim |", summary)
        self.assertNotIn("Motivos por par", summary)

    def test_forex_supreme_detail_ranking_gates_plan_and_weekly(self):
        plan = {"entry_reference": 1.085, "stop": 1.083, "stop_pips": 20.0,
                "tp1": 1.0875, "tp1_pips": 25.0, "tp1_r": 1.25,
                "tp2": 1.089, "tp2_pips": 40.0, "tp2_r": 2.0,
                "breakeven_rule": "mover para breakeven após +1R",
                "risk_pct": 1.0, "risk_amount": 10.0, "lots": 0.05,
                "pip_size": 0.0001}
        weekly = {"allowed": True, "trades_today": 0, "trades_week": 2,
                  "losses_week": 1}
        report = {
            "mode": "read_only", "execution_allowed": False,
            "timestamp_utc": "2026-12-16T17:21:00+00:00",
            "binary": {"status": "completed", "analyses": []},
            "forex": {"status": "completed",
                      "supreme_ranking": {
                          "ranking": [
                              {"symbol": "EURUSD", "score": 92.0,
                               "direction": "BUY", "decision": "SETUP_FORTE"},
                              {"symbol": "GBPUSD", "score": 71.0,
                               "direction": "SELL", "decision": "AGUARDAR"}],
                          "best_setup": "EURUSD"},
                      "analyses": [
                          {"symbol": "EURUSD", "score": 92.0, "approved": True,
                           "signal_actionable": False,
                           "direction_confirmed": "CALL",
                           "forex_supreme": {
                               "approved": True, "decision": "SETUP_FORTE",
                               "direction": "BUY", "score": 92.0,
                               "score_minimum": 90.0,
                               "gates": {"session": {"passed": True, "reason": None},
                                         "score": {"passed": True, "reason": None}},
                               "plan": plan, "weekly": weekly,
                               "valid_until_epoch": 1800000900.0,
                               "user_message": "🏛️ FOREX SUPREME · SINAL (análise, sem execução)"}},
                          {"symbol": "GBPUSD", "score": 71.0, "approved": False,
                           "signal_actionable": False,
                           "direction_confirmed": "PUT",
                           "forex_supreme": {
                               "approved": False, "decision": "AGUARDAR",
                               "direction": "SELL", "score": 71.0,
                               "score_minimum": 90.0,
                               "gates": {"score": {"passed": False,
                                                   "reason": "FOREX_SCORE_BELOW_90"}},
                               "plan": None, "weekly": weekly}}]},
        }
        summary = build_issue_summary(report, now_epoch=1800000000.0)
        self.assertIn("**Ranking Forex Supreme (4 pares principais):**", summary)
        self.assertIn("| EURUSD | 92.0 | BUY | SETUP_FORTE |", summary)
        self.assertIn("| GBPUSD | 71.0 | SELL | AGUARDAR |", summary)
        self.assertIn("**Melhor setup Forex:** EURUSD", summary)
        self.assertIn("gate session: aprovado", summary)
        self.assertIn("gate score: reprovado (FOREX_SCORE_BELOW_90)", summary)
        self.assertIn("plano: entrada 1.085 · stop 1.083 (20 pips)", summary)
        self.assertIn("TP1 1.0875 (25 pips · 1.25R)", summary)
        self.assertIn("risco 1% (US$ 10) · lote 0.05", summary)
        self.assertIn("gestão semanal: permitido", summary)
        self.assertIn("FOREX SUPREME · SINAL", summary)

    def test_forex_partial_detail_never_invents_fields(self):
        report = {
            "mode": "read_only", "execution_allowed": False,
            "forex": {"status": "completed", "analyses": [{
                "symbol": "USDJPY", "score": 80.0, "approved": False,
                "signal_actionable": False, "direction_confirmed": "PUT",
                "forex_supreme": {"approved": False, "decision": "AGUARDAR",
                                  "reasons": ["FOREX_SUPREME_ERROR:ValueError"]}}]},
        }
        summary = build_issue_summary(report)
        self.assertIn("Forex Supreme — USDJPY: AGUARDAR", summary)
        self.assertIn("gates: indisponível (FOREX_SUPREME_ERROR:ValueError)", summary)
        self.assertNotIn("plano:", summary)
        self.assertNotIn("Melhor setup Forex", summary)

    def test_empty_or_missing_report_never_raises(self):
        for report in (None, {}, {"binary": None}, {"binary": {"analyses": "x"}}):
            summary = build_issue_summary(report)
            self.assertIn("## Resultado do Scan (somente leitura)", summary)


if __name__ == "__main__":
    unittest.main()
