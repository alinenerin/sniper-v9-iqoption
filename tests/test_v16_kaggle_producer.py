"""Offline producer boundary tests: synthetic candles only, never sockets/orders."""
from __future__ import annotations

import copy
import datetime
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import v16_kaggle_producer as producer
from scripts import v16_kaggle_receiver as receiver
from scripts import v16_kaggle_transport as transport

SYMBOL = "EURUSD"
KEY = b"synthetic-only-test-key-material-32-bytes!"
KEY_ID = "fixture-key"
ISSUER = "fixture-sender"
AUDIENCE = "fixture-receiver"


def iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


def candle_rows(now: float, interval: int, count: int) -> list[dict]:
    latest_closed = int(now // interval) * interval - interval
    return [{"timestamp": latest_closed - (count - i - 1) * interval,
             "open": 1.1, "high": 1.1002, "low": 1.0998,
             "close": 1.1, "volume": 5.0} for i in range(count)]


def source_block(now: float, interval: int, requested: int) -> dict:
    name = "M1" if interval == 60 else "M5"
    return {
        "status": "OK", "validation_status": "PASS", "freshness_status": "PASS",
        "read_only": True, "provider": "IQ_OPTION_DIRECT",
        "provider_method": "IQ_Option.get_candles", "source": "IQ_OPTION_HISTORICAL",
        "cache_hit": False, "historical_requested": True,
        "symbol_requested": SYMBOL, "symbol_normalized": SYMBOL,
        "symbol_sent_to_provider": SYMBOL, "timeframe": name, "interval": interval,
        "candles_requested": requested, "request_timestamp": iso(now - 1),
        "response_timestamp": iso(now), "candles": candle_rows(now, interval, requested),
    }


def batch_fixture(now: float) -> dict:
    return {"ok": True, "requested_symbols": [SYMBOL], "collected_symbols": [SYMBOL],
            "symbols": {SYMBOL: {"cache_policy": "bypass",
                                  "m1": source_block(now, 60, 1000),
                                  "m5": source_block(now, 300, 31)}},
            "source": "IQ_OPTION_DIRECT", "read_only": True, "cache_policy": "bypass"}


def receiver_snapshot(now: float) -> dict:
    # Separate minimal synthetic fixture for transport/receiver contract only.
    return {"requested_symbols": [SYMBOL], "collected_symbols": [SYMBOL],
            "read_only": True, "execution_allowed": False, "executor_enabled": False,
            "signal_actionable": False,
            "symbols": {SYMBOL: {
                "m1": {"symbol": SYMBOL, "interval_seconds": 60, "timeframe": "M1",
                       "candles": candle_rows(now, 60, 120)},
                "m5": {"symbol": SYMBOL, "interval_seconds": 300, "timeframe": "M5",
                       "candles": candle_rows(now, 300, 30)}}}}


class ProducerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.batch = batch_fixture(self.now)
        self.no_network = patch.object(socket, "socket", side_effect=AssertionError("offline only"))
        self.no_network.start()
        self.addCleanup(self.no_network.stop)

    def assert_blocked(self, code, batch=None):
        with self.assertRaises(producer.ProducerBlocked) as caught:
            producer.produce_snapshot_batch(self.batch if batch is None else batch, now=self.now)
        self.assertEqual(caught.exception.code, code)

    def test_valid_m1_m5_coverage_still_refuses_unproven_origin(self):
        # Existing V16 gate: 1000 M1, 31 fetched M5 (one extra), closed bars,
        # continuity and at least 20 real overlapping complete M5 groups.
        self.assert_blocked("SOURCE_ATTESTATION_UNAVAILABLE")

    def test_missing_metadata_and_coverage_fail_closed(self):
        cases = []
        missing = copy.deepcopy(self.batch)
        del missing["symbols"][SYMBOL]["m1"]["response_timestamp"]
        cases.append(("M1_RESPONSE_TIMESTAMP_MISSING", missing))
        missing = copy.deepcopy(self.batch)
        del missing["symbols"][SYMBOL]["m5"]["timeframe"]
        cases.append(("M5_INTERVAL_METADATA_INVALID", missing))
        missing = copy.deepcopy(self.batch)
        missing["collected_symbols"] = []
        cases.append(("BATCH_SYMBOL_COVERAGE_MISMATCH", missing))
        missing = copy.deepcopy(self.batch)
        del missing["symbols"][SYMBOL]["m5"]
        cases.append(("M5_BLOCK_MISSING", missing))
        for code, candidate in cases:
            with self.subTest(code=code):
                self.assert_blocked(code, candidate)

    def test_untrusted_source_claim_and_execution_flags_rejected(self):
        forged = copy.deepcopy(self.batch)
        forged["source"] = "IQ_OPTION_DIRECT"
        forged["symbols"][SYMBOL]["m1"]["provider_method"] = "caller_supplied"
        self.assert_blocked("M1_SOURCE_METADATA_INVALID", forged)
        for unsafe in (True, 1, "false"):
            forged = copy.deepcopy(self.batch)
            forged["execution_allowed"] = unsafe
            self.assert_blocked("BATCH_EXECUTION_FLAG_UNSAFE", forged)
        # Producer does not require or synthesize execution_allowed.
        self.assertNotIn("execution_allowed", self.batch)

    def test_irregular_timestamps_and_gaps_rejected(self):
        for mutate, expected in (
            (lambda rows: rows.__setitem__(-2, {**rows[-2], "timestamp": rows[-2]["timestamp"] + 1}),
             "M1_TIMESTAMP_UNALIGNED"),
            (lambda rows: rows.__setitem__(-2, {**rows[-2], "timestamp": rows[-2]["timestamp"] - 60}),
             "M1_CANDLE_CONTRACT_INVALID"),
            (lambda rows: rows.__setitem__(-1, {**rows[-1], "timestamp": rows[-1]["timestamp"] + 60}),
             "V16_M1_COUNT"),
        ):
            altered = copy.deepcopy(self.batch)
            mutate(altered["symbols"][SYMBOL]["m1"]["candles"])
            self.assert_blocked(expected, altered)

    def test_repeated_batch_never_becomes_transmittable(self):
        for _ in range(2):
            self.assert_blocked("SOURCE_ATTESTATION_UNAVAILABLE")

    def test_no_transport_call_or_payload_is_produced(self):
        with patch.object(transport, "build_signed_request", side_effect=AssertionError("must not sign")) as sign:
            with self.assertRaises(producer.ProducerBlocked):
                producer.produce_snapshot_batch(self.batch, now=self.now)
        sign.assert_not_called()

    def test_synthetic_transport_receiver_integration_remains_unverified(self):
        """Existing authenticated path labels, but does not prove, origin."""
        observed = {}
        now = self.now
        body, headers = transport.build_signed_request(
            receiver_snapshot(now), key=KEY, key_id=KEY_ID, issuer=ISSUER,
            audience=AUDIENCE, now=now, nonce="Z" * 40)
        with tempfile.TemporaryDirectory() as folder:
            ledger = transport.SQLiteNonceLedger(Path(folder) / "nonces.sqlite")
            def analyzer(symbol, m1, m5, *, market, expected_snapshot):
                observed.update(symbol=symbol, m1=len(m1), m5=len(m5))
                return {"status": "analysis_blocked", "symbol": symbol, "market": market,
                        "origin_verified": False, "signal_actionable": False,
                        "execution_allowed": False, "signals": []}
            result = receiver.receive_and_analyze(
                body, headers, key=KEY, expected_key_id=KEY_ID,
                expected_issuer=ISSUER, expected_audience=AUDIENCE,
                ledger=ledger, symbol=SYMBOL, now=now, analyzer=analyzer)
        self.assertEqual(observed, {"symbol": SYMBOL, "m1": 120, "m5": 30})
        self.assertEqual(result["provenance_status"], "authenticated_claim_provider_unverified")
        self.assertIs(result["origin_verified"], False)
        self.assertIs(result["execution_allowed"], False)
        self.assertEqual(result["signals"], [])


if __name__ == "__main__":
    unittest.main()
