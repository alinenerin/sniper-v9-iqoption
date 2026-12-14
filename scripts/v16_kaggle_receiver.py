"""Read-only authenticated receiver adapter for the experimental V16 transport.

This module installs no HTTP route, opens no network connection, reads no
credentials, and never executes orders. The caller supplies already received
body/headers, an in-memory HMAC key, and a durable private SQLite nonce ledger.
An authenticated issuer is a key-holder claim, not proof of IQ Option origin.
"""
from __future__ import annotations

import math
import re
from typing import Any, Callable

from market_data_contract import normalize_and_validate, snapshot_id
from scripts import v16_kaggle_transport as transport


class ReceiverRejected(ValueError):
    """Sanitized fail-closed receiver error."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _reject(code: str) -> None:
    raise ReceiverRejected(code) from None


def _select_candles(snapshot: Any, symbol: str) -> tuple[list[dict], list[dict]]:
    """Project exactly one validated symbol and its raw M1/M5 OHLCV rows."""
    if type(snapshot) is not dict or type(snapshot.get("symbols")) is not dict:
        _reject("SNAPSHOT_SYMBOL_MAP_INVALID")
    symbols = snapshot["symbols"]
    # The transport validates canonical coverage; resolve aliases defensively
    # and require one exact canonical match rather than guessing a market.
    matches = [key for key in symbols if isinstance(key, str)
               and key.strip().upper().replace("/", "").replace("_OTC", "-OTC")
               == symbol.strip().upper().replace("/", "").replace("_OTC", "-OTC")]
    if len(matches) != 1:
        _reject("SYMBOL_NOT_UNIQUE_IN_SNAPSHOT")
    pair = symbols[matches[0]]
    if type(pair) is not dict:
        _reject("SYMBOL_PAYLOAD_INVALID")

    result = []
    for name, interval in (("m1", 60), ("m5", 300)):
        block = pair.get(name)
        if type(block) is not dict or type(block.get("candles")) is not list:
            _reject("TIMEFRAME_PAYLOAD_INVALID")
        rows = block["candles"]
        # Require the canonical six raw fields before the normalizer. Never
        # fill, sort, aggregate, substitute, or infer omitted OHLCV values.
        for row in rows:
            if type(row) is not dict or any(k not in row for k in
                    ("timestamp", "open", "high", "low", "close", "volume")):
                _reject("CANDLE_FIELDS_INVALID")
            for field in ("timestamp", "open", "high", "low", "close", "volume"):
                value = row[field]
                if type(value) not in (int, float) or not math.isfinite(float(value)):
                    _reject("CANDLE_VALUE_INVALID")
        try:
            normalized = normalize_and_validate(rows, symbol, interval)
        except Exception:
            _reject("CANDLE_CONTRACT_INVALID")
        if len(normalized) != len(rows):
            _reject("CANDLE_COUNT_CHANGED")
        # Re-project only the adapter's raw OHLCV schema; drop untrusted
        # provider metadata rather than forwarding it into model code.
        result.append([{field: row[field] for field in
                        ("timestamp", "open", "high", "low", "close", "volume")}
                       for row in normalized])
    return result[0], result[1]


def receive_and_analyze(body: bytes, headers: dict[str, Any], *, key: bytes,
                        expected_key_id: str, expected_issuer: str,
                        expected_audience: str, ledger: transport.SQLiteNonceLedger,
                        symbol: str, market: str = "binary", now: float | None = None,
                        analyzer: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Authenticate one request, adapt the selected bars, call the V16 bridge.

    `analyzer` is injectable for offline tests; by default the real
    `analyze_validated_candles` bridge is called. Bridge failures are sanitized.
    The nonce is durably claimed by the verifier before analysis, so failed
    analysis cannot make the authenticated request replayable. A future HTTP
    adapter must enforce HTTPS and reject duplicate raw header names before
    constructing this dict; this function is not an HTTP/TLS server.
    """
    if (type(symbol) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", symbol)
            or market not in ("binary", "otc")
            or symbol.upper().endswith("-OTC") != (market == "otc")):
        _reject("SYMBOL_OR_MARKET_INVALID")
    try:
        verified = transport.verify_signed_request(
            body, headers, key=key, expected_key_id=expected_key_id,
            expected_issuer=expected_issuer, expected_audience=expected_audience,
            ledger=ledger, now=now)
    except transport.TransportRejected as exc:
        _reject(exc.code)

    m1, m5 = _select_candles(verified["snapshot"], symbol)
    bridge_bundle = {"market": market, "symbol": symbol,
                     "m1_candles": m1, "m5_candles": m5}
    bridge_snapshot_id = snapshot_id(bridge_bundle)
    if analyzer is None:
        from scripts.v16_analysis_contract import analyze_validated_candles
        analyzer = analyze_validated_candles
    try:
        analysis = analyzer(symbol, m1, m5, market=market,
                            expected_snapshot=bridge_snapshot_id)
    except Exception:
        _reject("V16_ANALYSIS_BLOCKED")
    # Defense in depth at this adapter edge: accept only the existing
    # diagnostic projection, never raw engine/model output or unknown fields.
    allowed_analysis_fields = {
        "status", "symbol", "market", "analysis_performed", "origin_verified",
        "final_refresh_supplied", "signal_actionable", "execution_allowed",
        "signals", "reason", "darts_producer_diagnostic", "components",
        "snapshot_id", "provenance_status", "final_m5_status", "final_m5_reason",
    }
    if (type(analysis) is not dict or not set(analysis).issubset(allowed_analysis_fields)
            or type(analysis.get("status")) is not str
            or analysis.get("status") not in ("analysis_blocked", "analysis_partial")
            or type(analysis.get("symbol")) is not str
            or analysis.get("symbol") != symbol
            or type(analysis.get("market")) is not str
            or analysis.get("market") != market
            or analysis.get("signal_actionable") is not False
            or analysis.get("execution_allowed") is not False
            or analysis.get("origin_verified") is not False
            or analysis.get("signals") != [] or type(analysis.get("signals")) is not list):
        _reject("V16_OUTPUT_CONTRACT_INVALID")
    # The bridge's established projection reports blocked analyses as not
    # performed and partial analyses as performed. Keep these fields optional
    # for legacy diagnostic analyzers, but when supplied require evidence-bound
    # values; this adapter itself never performs a final refresh.
    if ("analysis_performed" in analysis
            and (type(analysis["analysis_performed"]) is not bool
                 or analysis["analysis_performed"] != (analysis["status"] == "analysis_partial"))):
        _reject("V16_OUTPUT_CONTRACT_INVALID")
    if ("final_refresh_supplied" in analysis
            and (type(analysis["final_refresh_supplied"]) is not bool
                 or analysis["final_refresh_supplied"] is not False)):
        _reject("V16_OUTPUT_CONTRACT_INVALID")
    if ("snapshot_id" in analysis
            and (type(analysis["snapshot_id"]) is not str
                 or analysis["snapshot_id"] != bridge_snapshot_id)):
        _reject("V16_OUTPUT_CONTRACT_INVALID")
    return {
        "status": "analysis_returned",
        "authenticated_issuer": verified["issuer"],
        "transport_snapshot_id": verified["snapshot_id"],
        "analysis_snapshot_id": bridge_snapshot_id,
        "analysis": analysis,
        "provenance_status": "authenticated_claim_provider_unverified",
        "origin_verified": False,
        "read_only": True,
        "execution_allowed": False,
        "signal_actionable": False,
        "signals": [],
    }
