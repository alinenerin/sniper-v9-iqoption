"""Fail-closed boundary for current_iq.snapshot_batch -> V16 transport.

The existing snapshot_batch metadata is useful for validation but is not an
origin attestation: source/provider strings and the candle rows are ordinary
mutable data. The transport authenticates only its configured HMAC key-holder,
not IQ Option. Until an independently verifiable origin proof exists, this
module validates the existing coverage gates and refuses to sign or transmit.
It never adds provenance, execution flags, credentials, or network behavior.
"""
from __future__ import annotations

import datetime
import math
import time
from typing import Any

from market_data_contract import canonical_symbol, normalize_and_validate
from scripts import v16_candle_adapter


class ProducerBlocked(ValueError):
    """Sanitized reason a batch cannot pass the producer boundary."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _block(code: str) -> None:
    raise ProducerBlocked(code) from None


def _iso_timestamp(value: Any, name: str) -> float:
    if type(value) is not str or not value:
        _block(name + "_MISSING")
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            _block(name + "_INVALID")
        stamp = parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        _block(name + "_INVALID")
    if not math.isfinite(stamp) or stamp <= 0:
        _block(name + "_INVALID")
    return stamp


def _validate_frame(block: Any, symbol: str, interval: int, now: float) -> list[dict]:
    name, timeframe = ("M1", "M1") if interval == 60 else ("M5", "M5")
    if type(block) is not dict:
        _block(name + "_BLOCK_MISSING")
    expected_source = {"IQ_OPTION_HISTORICAL", "IQ_OPTION_HISTORICAL_PLUS_CACHE"}
    if (block.get("status") != "OK" or block.get("validation_status") != "PASS"
            or block.get("freshness_status") != "PASS" or block.get("read_only") is not True
            or block.get("provider") != "IQ_OPTION_DIRECT"
            or block.get("provider_method") != "IQ_Option.get_candles"
            or block.get("source") not in expected_source
            or block.get("cache_hit") is not False
            or block.get("historical_requested") is not True):
        _block(name + "_SOURCE_METADATA_INVALID")
    for field in ("symbol_requested", "symbol_normalized", "symbol_sent_to_provider"):
        if canonical_symbol(block.get(field)) != symbol:
            _block(name + "_SYMBOL_METADATA_INVALID")
    if (block.get("timeframe") != timeframe or type(block.get("interval")) is not int
            or block.get("interval") != interval):
        _block(name + "_INTERVAL_METADATA_INVALID")
    expected_count = 1000 if interval == 60 else 31
    if (type(block.get("candles_requested")) is not int
            or block.get("candles_requested") != expected_count):
        _block(name + "_REQUEST_COVERAGE_INVALID")
    requested_at = _iso_timestamp(block.get("request_timestamp"), name + "_REQUEST_TIMESTAMP")
    responded_at = _iso_timestamp(block.get("response_timestamp"), name + "_RESPONSE_TIMESTAMP")
    if requested_at > responded_at + 2 or responded_at > now + 2:
        _block(name + "_METADATA_TIME_INVALID")

    rows = block.get("candles")
    if type(rows) is not list or not rows:
        _block(name + "_CANDLES_MISSING")
    try:
        normalized = normalize_and_validate(rows, symbol, interval)
    except Exception:
        _block(name + "_CANDLE_CONTRACT_INVALID")
    if len(normalized) != len(rows):
        _block(name + "_CANDLE_COVERAGE_INVALID")
    closed = []
    for index, row in enumerate(normalized):
        stamp = row["timestamp"]
        if stamp % interval:
            _block(name + "_TIMESTAMP_UNALIGNED")
        if stamp + interval > now:
            if index != len(normalized) - 1:
                _block(name + "_TIMESTAMP_IRREGULAR")
        else:
            closed.append(row)
    if not closed:
        _block(name + "_CLOSED_COVERAGE_INSUFFICIENT")
    for previous, current in zip(closed, closed[1:]):
        if current["timestamp"] - previous["timestamp"] != interval:
            _block(name + "_TIMESTAMP_IRREGULAR")
    return closed


def validate_snapshot_batch(batch: Any, *, now: float | None = None) -> None:
    """Validate existing snapshot_batch shape and V16 gates, then refuse.

    No successful return or transport API is provided intentionally. A valid
    batch still ends in SOURCE_ATTESTATION_UNAVAILABLE; caller-supplied source
    labels cannot establish provider origin. `execution_allowed` is not
    required or synthesized because current_iq.snapshot_batch omits it.
    """
    observed = time.time() if now is None else now
    if (type(observed) not in (int, float) or not math.isfinite(observed)
            or observed <= 0):
        _block("OBSERVATION_TIME_INVALID")
    if type(batch) is not dict:
        _block("BATCH_NOT_OBJECT")
    if (batch.get("ok") is not True or batch.get("read_only") is not True
            or batch.get("source") != "IQ_OPTION_DIRECT"
            or batch.get("cache_policy") != "bypass"):
        _block("BATCH_SOURCE_OR_READONLY_METADATA_INVALID")
    if "execution_allowed" in batch and batch["execution_allowed"] is not False:
        _block("BATCH_EXECUTION_FLAG_UNSAFE")
    requested, collected, symbols = (batch.get("requested_symbols"),
                                     batch.get("collected_symbols"), batch.get("symbols"))
    if type(requested) is not list or not requested or type(collected) is not list or type(symbols) is not dict:
        _block("BATCH_COVERAGE_METADATA_MISSING")
    requested_keys = [canonical_symbol(value) for value in requested]
    collected_keys = [canonical_symbol(value) for value in collected]
    map_keys = [canonical_symbol(value) for value in symbols]
    if (any(value is None for value in requested_keys + collected_keys + map_keys)
            or len(set(requested_keys)) != len(requested_keys)
            or len(set(collected_keys)) != len(collected_keys)
            or len(set(map_keys)) != len(map_keys)
            or requested_keys != collected_keys or set(map_keys) != set(requested_keys)):
        _block("BATCH_SYMBOL_COVERAGE_MISMATCH")

    for raw_symbol, pair in symbols.items():
        symbol = canonical_symbol(raw_symbol)
        if type(pair) is not dict:
            _block("PAIR_METADATA_MISSING")
        if pair.get("cache_policy") != "bypass":
            _block("PAIR_CACHE_POLICY_INVALID")
        m1 = _validate_frame(pair.get("m1"), symbol, 60, float(observed))
        m5 = _validate_frame(pair.get("m5"), symbol, 300, float(observed))
        # Use the V16 adapter's existing continuity, freshness, and independent
        # M1/M5 overlap gates. No aggregation, sorting, or gap repair is done.
        try:
            v16_candle_adapter._validate(symbol, "otc" if symbol.endswith("-OTC") else "binary",
                                         m1, m5, float(observed))
        except Exception as exc:
            reason = str(exc)
            if reason in {
                "M1_COUNT", "M1_NOT_CLOSED", "M1_UNALIGNED", "M1_GAP_OR_ORDER",
                "M1_STALE", "M1_RECENT_CONTINUITY", "M5_COUNT", "M5_NOT_CLOSED",
                "M5_UNALIGNED", "M5_GAP_OR_ORDER", "M5_STALE", "M5_RECENT_CONTINUITY",
                "M1_M5_MISSING_PARENT", "M1_M5_MISMATCH", "M1_M5_INSUFFICIENT_OVERLAP",
            }:
                _block("V16_" + reason)
            _block("V16_COVERAGE_GATE_FAILED")

    # This boundary cannot verify a signature from the broker or an upstream
    # attestation. The transport's own HMAC would attest only its key holder.
    _block("SOURCE_ATTESTATION_UNAVAILABLE")


def produce_snapshot_batch(batch: Any, *, now: float | None = None) -> None:
    """Public producer entry point; refuses all batches until origin is proven."""
    return validate_snapshot_batch(batch, now=now)
