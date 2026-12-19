"""Partial warm readiness: one stuck pair must not discard the fresh ones.

Regression for run 49810128193: warmup stuck at ready=9/10 for ~6 minutes,
then WARM_CACHE_READINESS_TIMEOUT blocked all 10 pairs (ok=0 failed=10).
"""
import contextlib
import io
import json
import os
import runpy
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlparse
from unittest.mock import patch

from live_stream_cache import assess_pair, pair_payload
from scripts.warm_readonly_gateway import (
    SYMBOLS, partial_ready_threshold, select_ready_symbols, validate_symbol,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = time.time()


def candle_rows(interval, count, last_open):
    return [
        {"timestamp": last_open - interval * (count - i - 1),
         "open": 1.10, "high": 1.101, "low": 1.099, "close": 1.1005, "volume": 1}
        for i in range(count)
    ]


def make_snapshot(ready_count=10):
    now = time.time()
    m1_last = int(now // 60) * 60 - 60
    m5_last = int(now // 300) * 300 - 300
    symbols = {}
    for symbol in SYMBOLS[:ready_count]:
        assessment = assess_pair(candle_rows(60, 1000, m1_last),
                                 candle_rows(300, 31, m5_last),
                                 now - 2, now - 3, now=now)
        symbols[symbol] = pair_payload(symbol, assessment)
    return {"ok": ready_count == len(SYMBOLS), "ready": ready_count == len(SYMBOLS),
            "partial": ready_count < len(SYMBOLS), "status": "warming",
            "ready_symbols": list(SYMBOLS[:ready_count]),
            "symbols": symbols, "observed_timestamp": now,
            "read_only": True, "execution_allowed": False,
            "executor_enabled": False}


class SelectReadySymbolsTests(unittest.TestCase):
    def test_nine_of_ten_proceeds_and_names_the_missing_pair(self):
        ready, blocked = select_ready_symbols(make_snapshot(9), SYMBOLS)
        self.assertEqual(ready, list(SYMBOLS[:9]))
        self.assertEqual(list(blocked), [SYMBOLS[9]])
        self.assertTrue(blocked[SYMBOLS[9]])

    def test_ready_claim_with_invalid_pair_is_blocked_not_trusted(self):
        snapshot = make_snapshot(10)
        snapshot["symbols"][SYMBOLS[0]]["m1"]["stream_fresh"] = False
        ready, blocked = select_ready_symbols(snapshot, SYMBOLS)
        self.assertNotIn(SYMBOLS[0], ready)
        self.assertEqual(len(ready), 9)
        self.assertTrue(any("M1_NOT_FRESH" in e for e in blocked[SYMBOLS[0]]))
        self.assertTrue(validate_symbol(snapshot, SYMBOLS[0]))

    def test_no_ready_pair_selects_nothing(self):
        ready, blocked = select_ready_symbols(make_snapshot(0), SYMBOLS)
        self.assertEqual(ready, [])
        self.assertEqual(len(blocked), len(SYMBOLS))

    def test_executor_guard_blocks_everything(self):
        snapshot = make_snapshot(10)
        snapshot["executor_enabled"] = True
        ready, blocked = select_ready_symbols(snapshot, SYMBOLS)
        self.assertEqual(ready, [])
        self.assertTrue(all("EXECUTOR_GUARD_MISSING" in e for e in blocked.values()))

    def test_partial_threshold_is_half_rounded_up(self):
        self.assertEqual(partial_ready_threshold(10), 5)
        self.assertEqual(partial_ready_threshold(9), 5)
        self.assertEqual(partial_ready_threshold(1), 1)


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def run_fetch(snapshot, payout_side_effect=None):
    calls = []

    def fake_urlopen(url, timeout=None):
        path = urlparse(url).path
        calls.append((path, timeout))
        if path == "/health":
            return _Response({"status": "connected"})
        if path == "/api/market/prewarm":
            return _Response({"status": "warming", "symbols": SYMBOLS,
                              "read_only": True, "execution_allowed": False})
        if path == "/api/market/warm_snapshot":
            return _Response(snapshot)
        if path == "/api/market/payout":
            if payout_side_effect is not None:
                raise payout_side_effect
            return _Response({"ok": True, "payout": 85, "read_only": True})
        raise AssertionError(f"unexpected request path {path}")

    with tempfile.TemporaryDirectory() as cwd:
        old_cwd = os.getcwd()
        env = dict(os.environ)
        env.update({"MARKET_GATEWAY_URL": "https://mock-gateway.invalid",
                    "SYMBOLS": "ALL_AVAILABLE", "USE_WARM_STREAM": "true",
                    "FAST_TRIAGE": "true", "INCLUDE_OTC": "false",
                    "OTC_ONLY": "false", "WARMUP_TIMEOUT_SECONDS": "10",
                    "WARMUP_STALL_SECONDS": "1",
                    "FETCH_TIMEOUT_SECONDS": "3", "FETCH_RETRIES": "0",
                    "REQUIRE_PAYOUT": "false"})
        stdout = io.StringIO()
        try:
            os.chdir(cwd)
            with patch.dict(os.environ, env), \
                    patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                    contextlib.redirect_stdout(stdout):
                try:
                    runpy.run_path(str(ROOT / "scripts/fetch_market_gateway.py"),
                                   run_name="__main__")
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        finally:
            os.chdir(old_cwd)
        market = json.loads((Path(cwd) / "reports/market_data.json").read_text())
    return code, market, calls, stdout.getvalue()


class FetchPartialIntegrationTests(unittest.TestCase):
    def test_nine_ready_pairs_exit_zero_and_block_the_stuck_one(self):
        code, market, _calls, stdout = run_fetch(make_snapshot(9))
        self.assertEqual(code, 0)
        self.assertEqual(sorted(market["fresh_symbols"]), sorted(SYMBOLS[:9]))
        stuck = market["symbols"][SYMBOLS[9]]
        self.assertEqual(stuck["fetch_status"]["status"], "blocked")
        self.assertEqual(stuck["fetch_status"]["reason"], "WARM_PAIR_NOT_READY")
        self.assertEqual(stuck["candles"]["candles"], [])
        self.assertIn(f"missing=['{SYMBOLS[9]}']", stdout)
        self.assertIn("warmup_partial_proceed ready=9/10", stdout)

    def test_no_ready_pair_still_fails(self):
        code, market, _calls, _stdout = run_fetch(make_snapshot(0))
        self.assertEqual(code, 1)
        self.assertEqual(market["fresh_symbols"], [])

    def test_payout_timeout_is_unknown_and_never_blocks(self):
        code, market, calls, _stdout = run_fetch(
            make_snapshot(10), payout_side_effect=TimeoutError("slow"))
        self.assertEqual(code, 0)
        self.assertEqual(len(market["fresh_symbols"]), 10)
        payout_calls = [c for c in calls if c[0] == "/api/market/payout"]
        # Exactly one short attempt per fresh pair, no retry storm.
        self.assertEqual(len(payout_calls), 10)
        self.assertTrue(all(timeout <= 10 for _path, timeout in payout_calls))
        self.assertTrue(all(v.get("payout") is None
                            for v in market["payouts"].values()))

    def test_otc_payout_is_advisory_not_mandatory_by_default(self):
        # Regression 2026-12-19: PAYOUT_FETCH_FAILED zeroed three OTC scans
        # because -OTC symbols were automatically payout-required.
        source = (ROOT / "scripts/fetch_market_gateway.py").read_text()
        self.assertIn("payout_required = [s for s in symbols if payout_required_env]",
                      source)
        self.assertNotIn("endswith('-OTC') or os.getenv('REQUIRE_PAYOUT'", source)


if __name__ == "__main__":
    unittest.main()
