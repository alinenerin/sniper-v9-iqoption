"""Offline protocol/adversarial tests; never open sockets or use live candles."""
from __future__ import annotations

import hashlib
import hmac
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import v16_kaggle_transport as transport

KEY = b"offline-test-key-material-32-bytes-minimum!!"
KEY_ID = "test-rotating-key"
ISSUER = "iqoption-readonly-gateway"
AUDIENCE = "private-kaggle-v16"
NOW = 1_800_000_000.0
NONCE = "A" * 32


def fixture_snapshot():
    m1, m5 = [], []
    for i in range(120):
        stamp = int(NOW) - (120 - i) * 60
        price = 1.1 + i / 100000
        m1.append({"timestamp": stamp, "open": price, "high": price + .0001,
                   "low": price - .0001, "close": price, "volume": 1})
    for i in range(30):
        stamp = int(NOW) - (30 - i) * 300
        price = 1.2 + i / 100000
        m5.append({"timestamp": stamp, "open": price, "high": price + .0001,
                   "low": price - .0001, "close": price, "volume": 1})
    return {
        "requested_symbols": ["EURUSD"], "collected_symbols": ["EURUSD"],
        "symbols": {"EURUSD": {
            "m1": {"symbol": "EURUSD", "interval": 60, "timeframe": "M1", "candles": m1},
            "m5": {"symbol": "EURUSD", "interval": 300, "timeframe": "M5", "candles": m5},
        }}, "read_only": True, "execution_allowed": False,
    }


def sign(snapshot=None, *, nonce=NONCE):
    return transport.build_signed_request(
        fixture_snapshot() if snapshot is None else snapshot, key=KEY,
        key_id=KEY_ID, issuer=ISSUER, audience=AUDIENCE, now=NOW, nonce=nonce)


def sign_envelope(envelope):
    body = transport._canonical_json(envelope)
    signature = hmac.new(KEY, transport._message(KEY_ID, body), hashlib.sha256).hexdigest()
    return body, {"Content-Type": "application/json", "X-V16-Key-Id": KEY_ID,
                  "X-V16-Signature": signature}


def ledger(folder, max_entries=100):
    return transport.SQLiteNonceLedger(Path(folder) / "nonces.sqlite", max_entries=max_entries)


class NoNetwork(unittest.TestCase):
    def setUp(self):
        self.socket_patch = patch.object(socket, "socket", side_effect=AssertionError("network forbidden"))
        self.connection_patch = patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden"))
        self.socket_patch.start()
        self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)
        self.addCleanup(self.socket_patch.stop)

    def assert_rejected(self, code, function, *args, **kwargs):
        with self.assertRaises(transport.TransportRejected) as caught:
            function(*args, **kwargs)
        self.assertEqual(str(caught.exception), code)

    def test_positive_snapshot_identity_readonly_and_replay_protection(self):
        with tempfile.TemporaryDirectory() as folder:
            body, headers = sign()
            replay = ledger(folder)
            result = transport.verify_signed_request(
                body, headers, key=KEY, expected_key_id=KEY_ID,
                expected_issuer=ISSUER, expected_audience=AUDIENCE,
                ledger=replay, now=NOW)
            self.assertTrue(result["ok"])
            self.assertTrue(result["read_only"])
            self.assertFalse(result["execution_allowed"])
            self.assertEqual(result["snapshot_id"], transport.contract_snapshot_id(result["snapshot"]))
            self.assertEqual(len(result["snapshot"]["symbols"]["EURUSD"]["m1"]["candles"]), 120)
            self.assertEqual((Path(folder) / "nonces.sqlite").stat().st_mode & 0o777, 0o600)
            self.assert_rejected("REPLAY_DETECTED", transport.verify_signed_request,
                body, headers, key=KEY, expected_key_id=KEY_ID,
                expected_issuer=ISSUER, expected_audience=AUDIENCE, ledger=replay, now=NOW)
            # Persisted nonce remains rejected by a separate ledger object.
            self.assert_rejected("REPLAY_DETECTED", transport.verify_signed_request,
                body, headers, key=KEY, expected_key_id=KEY_ID,
                expected_issuer=ISSUER, expected_audience=AUDIENCE,
                ledger=ledger(folder), now=NOW)

    def test_tamper_key_headers_identity_and_route_rejected(self):
        body, headers = sign()
        altered = bytearray(body)
        altered[-2] ^= 1
        with tempfile.TemporaryDirectory() as folder:
            replay = ledger(folder)
            cases = [
                ("SIGNATURE_MISMATCH", bytes(altered), headers, KEY, "POST", transport.PATH),
                ("SIGNATURE_MISMATCH", body, headers, b"X" * 40, "POST", transport.PATH),
                ("AUTH_HEADERS_INVALID", body, dict(headers, **{"X-V16-Key-Id": "other"}), KEY, "POST", transport.PATH),
                ("METHOD_OR_PATH_REJECTED", body, headers, KEY, "GET", transport.PATH),
                ("METHOD_OR_PATH_REJECTED", body, headers, KEY, "POST", "/api/market/candles"),
            ]
            for code, b, h, k, method, path in cases:
                with self.subTest(code=code, method=method, path=path):
                    self.assert_rejected(code, transport.verify_signed_request,
                        b, h, key=k, expected_key_id=KEY_ID,
                        expected_issuer=ISSUER, expected_audience=AUDIENCE,
                        ledger=replay, method=method, path=path, now=NOW)
            for field, wrong, expected in (
                    ("issuer", "rogue-source", "IDENTITY_MISMATCH"),
                    ("audience", "other-notebook", "IDENTITY_MISMATCH"),
                    ("provenance", "untrusted-proxy", "PROVENANCE_INVALID")):
                envelope = json.loads(body)
                envelope[field] = wrong
                bad_body, bad_headers = sign_envelope(envelope)
                self.assert_rejected(expected, transport.verify_signed_request,
                    bad_body, bad_headers, key=KEY, expected_key_id=KEY_ID,
                    expected_issuer=ISSUER, expected_audience=AUDIENCE,
                    ledger=replay, now=NOW)

    def test_expired_stale_future_and_snapshot_digest_mismatch_rejected(self):
        body, headers = sign()
        with tempfile.TemporaryDirectory() as folder:
            replay = ledger(folder)
            for observed in (NOW + 91, NOW + 500):
                self.assert_rejected("REQUEST_EXPIRED_OR_NOT_FRESH",
                    transport.verify_signed_request, body, headers, key=KEY,
                    expected_key_id=KEY_ID, expected_issuer=ISSUER,
                    expected_audience=AUDIENCE, ledger=replay, now=observed)
            changed = fixture_snapshot()
            changed["symbols"]["EURUSD"]["m1"]["candles"][-1]["close"] += .00001
            envelope = json.loads(body)
            envelope["snapshot"] = changed
            bad_body, bad_headers = sign_envelope(envelope)
            self.assert_rejected("SNAPSHOT_ID_MISMATCH", transport.verify_signed_request,
                bad_body, bad_headers, key=KEY, expected_key_id=KEY_ID,
                expected_issuer=ISSUER, expected_audience=AUDIENCE,
                ledger=replay, now=NOW)
        stale = fixture_snapshot()
        stale["symbols"]["EURUSD"]["m1"]["candles"][-1]["timestamp"] -= 180
        self.assert_rejected("SNAPSHOT_STALE_OR_INCOMPLETE", sign, stale)

    def test_duplicate_json_oversize_nonfinite_and_schema_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            replay = ledger(folder)
            body = b'{"version":1,"version":1}'
            headers = {"Content-Type": "application/json", "X-V16-Key-Id": KEY_ID,
                       "X-V16-Signature": hmac.new(KEY, transport._message(KEY_ID, body), hashlib.sha256).hexdigest()}
            self.assert_rejected("BODY_INVALID_JSON", transport.verify_signed_request,
                body, headers, key=KEY, expected_key_id=KEY_ID,
                expected_issuer=ISSUER, expected_audience=AUDIENCE, ledger=replay, now=NOW)
            self.assert_rejected("BODY_SIZE_INVALID", transport.verify_signed_request,
                b"x" * (transport.MAX_BODY_BYTES + 1), headers, key=KEY,
                expected_key_id=KEY_ID, expected_issuer=ISSUER,
                expected_audience=AUDIENCE, ledger=replay, now=NOW)
        self.assert_rejected("INVALID_JSON_VALUE", transport._canonical_json, {"x": float("nan")})
        for changed, code in (({"execution_allowed": True}, "SNAPSHOT_READONLY_GUARD_FAILED"),
                              ({"requested_symbols": ["EURUSD", "GBPUSD"]}, "SNAPSHOT_CONTRACT_INVALID")):
            snapshot = fixture_snapshot()
            snapshot.update(changed)
            self.assert_rejected(code, sign, snapshot)
        missing_volume = fixture_snapshot()
        del missing_volume["symbols"]["EURUSD"]["m1"]["candles"][0]["volume"]
        self.assert_rejected("SNAPSHOT_CANDLE_INVALID", sign, missing_volume)

    def test_endpoint_requires_https_exact_route_and_no_credentials(self):
        for endpoint in (
            "http://collector.example" + transport.PATH,
            "https://user:pass@collector.example" + transport.PATH,
            "https://collector.example/api/market/candles",
            "https://collector.example" + transport.PATH + "?redirect=1",
            "https://collector.example" + transport.PATH + "#fragment",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(transport.TransportRejected):
                    transport._validate_endpoint(endpoint)
        context = transport._tls_context()
        self.assertEqual(context.verify_mode.name, "CERT_REQUIRED")
        self.assertTrue(context.check_hostname)
        self.assertIsNone(context.keylog_filename)
        self.assertIsNone(transport._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere"))
        # No configured endpoint is contacted in this task.
        with patch.object(transport, "build_opener", side_effect=AssertionError("no network")):
            with self.assertRaises(AssertionError):
                transport.post_signed_snapshot("https://collector.example" + transport.PATH,
                    fixture_snapshot(), key=KEY, key_id=KEY_ID,
                    issuer=ISSUER, audience=AUDIENCE, now=NOW,
                    trusted_endpoint="https://collector.example" + transport.PATH)

    def test_replay_ledger_capacity_and_invalid_key_nonce(self):
        with tempfile.TemporaryDirectory() as folder:
            replay = ledger(folder, max_entries=1)
            replay.claim(ISSUER, AUDIENCE, NONCE, now=NOW)
            self.assert_rejected("LEDGER_CAPACITY_REACHED", replay.claim,
                ISSUER, AUDIENCE, "B" * 32, now=NOW)
            self.assert_rejected("REPLAY_DETECTED", ledger(folder, max_entries=1).claim,
                ISSUER, AUDIENCE, NONCE, now=NOW)
        self.assert_rejected("HMAC_KEY_INVALID", transport.build_signed_request,
            fixture_snapshot(), key=b"short", key_id=KEY_ID,
            issuer=ISSUER, audience=AUDIENCE, now=NOW)
        self.assert_rejected("NONCE_INVALID", sign, fixture_snapshot(), nonce="weak")


if __name__ == "__main__":
    unittest.main()
