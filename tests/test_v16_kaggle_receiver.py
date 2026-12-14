"""Offline-only integration and hostile-input tests for the Kaggle receiver."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import v16_kaggle_receiver as receiver
from scripts import v16_kaggle_transport as transport


KEY = b"offline-test-only-key-material-32-bytes!"
KEY_ID = "offline-test-key"
ISSUER = "synthetic-test-sender"
AUDIENCE = "synthetic-v16-receiver"
SYMBOL = "EURUSD"


def synthetic_snapshot(now: float) -> dict:
    """Build aligned, closed, flat OHLCV only; no external data or network."""
    latest_m1 = int((now - 60) // 60 * 60)
    latest_m5 = int((now - 300) // 300 * 300)

    def rows(first: int, count: int, interval: int) -> list[dict]:
        return [{"timestamp": first + i * interval,
                 "open": 1.1, "high": 1.1, "low": 1.1,
                 "close": 1.1, "volume": 1.0}
                for i in range(count)]

    m1 = rows(latest_m1 - 999 * 60, 1000, 60)
    m5 = rows(latest_m5 - 201 * 300, 202, 300)
    return {
        "requested_symbols": [SYMBOL],
        "collected_symbols": [SYMBOL],
        "read_only": True,
        "execution_allowed": False,
        "executor_enabled": False,
        "signal_actionable": False,
        "symbols": {SYMBOL: {
            "m1": {"symbol": SYMBOL, "interval_seconds": 60,
                   "timeframe": "M1", "candles": m1},
            "m5": {"symbol": SYMBOL, "interval_seconds": 300,
                   "timeframe": "M5", "candles": m5},
        }},
    }


class ReceiverIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="v16-kaggle-receiver-test-")
        self.addCleanup(self.temp.cleanup)
        self.ledger = transport.SQLiteNonceLedger(Path(self.temp.name) / "nonce.sqlite")
        self.now = time.time()
        self.snapshot = synthetic_snapshot(self.now)

    def request(self, *, issuer=ISSUER, audience=AUDIENCE, nonce=None, snapshot=None):
        return transport.build_signed_request(
            self.snapshot if snapshot is None else snapshot, key=KEY,
            key_id=KEY_ID, issuer=issuer, audience=audience,
            now=self.now, nonce=nonce)

    def receive(self, body, headers, **kwargs):
        market = kwargs.pop("market", "binary")
        return receiver.receive_and_analyze(
            body, headers, key=KEY, expected_key_id=KEY_ID,
            expected_issuer=ISSUER, expected_audience=AUDIENCE,
            ledger=self.ledger, symbol=SYMBOL, market=market,
            now=kwargs.pop("now", self.now), **kwargs)

    def test_transport_receiver_real_bridge_entrypoint_offline(self):
        """Run transport -> receiver -> actual bridge validation/projection.

        The subprocess/model engine is mocked at its existing seam; no model,
        gateway, credential, network or persistent app state is involved.
        """
        body, headers = self.request()
        bridge_engine_result = {
            "mode": "analysis_only", "origin_verified": False,
            "final_refresh_supplied": False, "signal_actionable": False,
            "execution_allowed": False, "signals": [],
            "analysis": {"market": "binary", "symbol": SYMBOL,
                         "status": "blocked", "reason": "TEST_OFFLINE_BLOCKED",
                         "read_only": True, "execution_allowed": False,
                         "executor_enabled": False},
        }
        from scripts import v16_model_snapshot_bridge as model_bridge
        reports_dir = Path(self.temp.name) / "model-reports"

        def mocked_engine(symbol, m1, m5, *, market, timeout=60):
            diagnostics = model_bridge.produce_bundle_artifacts(
                symbol, market, m1, m5, reports_dir=reports_dir)
            self.assertEqual(set(diagnostics), {"timesfm", "xgboost", "finbert"})
            return bridge_engine_result

        with patch.object(model_bridge, "_run_model",
                          return_value=(None, "OFFLINE_MODEL_MOCKED")) as model_runner:
            with patch("scripts.v16_analysis_contract.analyze_candles",
                       side_effect=mocked_engine) as engine:
                result = self.receive(body, headers)
        engine.assert_called_once()
        self.assertEqual(model_runner.call_count, 2)
        timesfm = json.loads((reports_dir / "timesfm_inference.json").read_text())
        self.assertIs(timesfm["provenance"]["origin_verified"], False)
        self.assertEqual(timesfm["provenance"]["origin"],
                         "caller_supplied_validated_candles")
        self.assertEqual(result["status"], "analysis_returned")
        self.assertEqual(result["analysis"]["status"], "analysis_blocked")
        self.assertEqual(result["analysis"]["reason"], "TEST_OFFLINE_BLOCKED")
        self.assertEqual(result["authenticated_issuer"], ISSUER)
        self.assertEqual(result["provenance_status"],
                         "authenticated_claim_provider_unverified")
        self.assertIs(result["origin_verified"], False)
        self.assertIs(result["read_only"], True)
        self.assertIs(result["execution_allowed"], False)
        self.assertIs(result["signal_actionable"], False)
        self.assertEqual(result["signals"], [])

    def test_adapter_projects_exact_raw_rows_and_bound_bundle(self):
        body, headers = self.request()
        observed = {}

        def mocked_bridge(symbol, m1, m5, *, market, expected_snapshot):
            observed.update(symbol=symbol, market=market, m1=m1, m5=m5,
                            expected_snapshot=expected_snapshot)
            return {"status": "analysis_blocked", "symbol": symbol,
                    "market": market, "analysis_performed": False,
                    "origin_verified": False, "final_refresh_supplied": False,
                    "signal_actionable": False, "execution_allowed": False,
                    "signals": [], "reason": "TEST_MOCK_BLOCKED"}

        result = self.receive(body, headers, analyzer=mocked_bridge)
        self.assertEqual(len(observed["m1"]), 1000)
        self.assertEqual(len(observed["m5"]), 202)
        self.assertEqual(set(observed["m1"][0]),
                         {"timestamp", "open", "high", "low", "close", "volume"})
        self.assertEqual(observed["symbol"], SYMBOL)
        self.assertEqual(observed["market"], "binary")
        self.assertEqual(result["analysis_snapshot_id"], observed["expected_snapshot"])

    def test_signature_tamper_rejected_before_analysis(self):
        body, headers = self.request()
        altered = body[:-1] + (b" " if body[-1:] != b" " else b"!")
        called = []
        with self.assertRaises(receiver.ReceiverRejected) as caught:
            self.receive(altered, headers,
                         analyzer=lambda *a, **k: called.append(True))
        self.assertEqual(caught.exception.code, "SIGNATURE_MISMATCH")
        self.assertEqual(called, [])

    def test_nonce_replay_rejected(self):
        body, headers = self.request(nonce="A" * 40)
        safe = lambda *a, **k: {
            "status": "analysis_blocked", "symbol": SYMBOL, "market": "binary",
            "origin_verified": False, "final_refresh_supplied": False,
            "signal_actionable": False, "execution_allowed": False, "signals": []}
        self.receive(body, headers, analyzer=safe)
        with self.assertRaises(receiver.ReceiverRejected) as caught:
            self.receive(body, headers, analyzer=safe)
        self.assertEqual(caught.exception.code, "REPLAY_DETECTED")

    def test_wrong_issuer_and_audience_rejected(self):
        for kwargs in ({"issuer": "untrusted-sender"},
                       {"audience": "different-receiver"}):
            body, headers = self.request(**kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(receiver.ReceiverRejected) as caught:
                    self.receive(body, headers)
                self.assertEqual(caught.exception.code, "IDENTITY_MISMATCH")

    def test_expired_and_stale_request_rejected(self):
        body, headers = self.request()
        with self.assertRaises(receiver.ReceiverRejected) as caught:
            self.receive(body, headers, now=self.now + 200)
        self.assertEqual(caught.exception.code, "REQUEST_EXPIRED_OR_NOT_FRESH")

    def test_symbol_market_mismatch_rejected_before_analysis(self):
        body, headers = self.request()
        with self.assertRaises(receiver.ReceiverRejected) as caught:
            self.receive(body, headers, market="otc")
        self.assertEqual(caught.exception.code, "SYMBOL_OR_MARKET_INVALID")

    def test_incoherent_analysis_metadata_rejected(self):
        cases = (
            ("symbol", "GBPUSD"),
            ("market", "otc"),
            ("analysis_performed", True),
            ("final_refresh_supplied", True),
            ("snapshot_id", "0" * 32),
        )
        for index, (field, value) in enumerate(cases, start=1):
            with self.subTest(field=field):
                body, headers = self.request(nonce=f"{index:040d}")

                def forged(symbol, m1, m5, *, market, expected_snapshot):
                    result = {
                        "status": "analysis_blocked", "symbol": symbol,
                        "market": market, "analysis_performed": False,
                        "origin_verified": False, "final_refresh_supplied": False,
                        "signal_actionable": False, "execution_allowed": False,
                        "signals": [],
                    }
                    result[field] = value
                    return result

                with self.assertRaises(receiver.ReceiverRejected) as caught:
                    self.receive(body, headers, analyzer=forged)
                self.assertEqual(caught.exception.code, "V16_OUTPUT_CONTRACT_INVALID")

    def test_downstream_actionable_output_rejected(self):
        body, headers = self.request()
        unsafe = {"status": "bad", "symbol": SYMBOL, "market": "binary",
                  "origin_verified": True, "signal_actionable": True,
                  "execution_allowed": True, "signals": ["CALL"]}
        with self.assertRaises(receiver.ReceiverRejected) as caught:
            self.receive(body, headers, analyzer=lambda *a, **k: unsafe)
        self.assertEqual(caught.exception.code, "V16_OUTPUT_CONTRACT_INVALID")


if __name__ == "__main__":
    unittest.main()
