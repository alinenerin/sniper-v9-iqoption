"""Validate current read-only IQ live-buffer data for final signal timing."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import time
from typing import Any

LIVE_SOURCE = "IQ_OPTION_DIRECT_LIVE_STREAM_BUFFER"
M1_MAX_AGE_SECONDS = 90
M5_MAX_AGE_SECONDS = 300
M5_MIN_CLOSED = 25
M1_MIN_HISTORY = 1000


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat() if epoch is not None else None


def _valid_rows(rows: Any) -> list[tuple[float, dict[str, Any]]]:
    valid: dict[float, dict[str, Any]] = {}
    if not isinstance(rows, list):
        return []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ts = float(row.get("timestamp"))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(ts):
            valid[ts] = dict(row)
    return sorted(valid.items())


def _lane(snapshot: dict[str, Any], symbol: str, timeframe: str,
          interval: int, min_raw: int, min_closed: int, max_age: int,
          *, now: float) -> dict[str, Any]:
    pair = (snapshot.get("symbols") or {}).get(symbol)
    source = pair.get(timeframe) if isinstance(pair, dict) else None
    source = source if isinstance(source, dict) else {}
    observed = source.get("observed_timestamp")
    try:
        observed = float(observed) if observed is not None else now
    except (TypeError, ValueError, OverflowError):
        observed = now
    stream_age = source.get("stream_update_age_seconds")
    try:
        stream_age = float(stream_age) if stream_age is not None else None
    except (TypeError, ValueError, OverflowError):
        stream_age = None

    rows = _valid_rows(source.get("candles"))
    closed = [(ts, row) for ts, row in rows if ts + interval <= observed]
    latest = closed[-1][0] if closed else None
    age = max(0.0, observed - (latest + interval)) if latest is not None else None
    errors: list[str] = []
    if snapshot.get("ok") is not True or snapshot.get("ready") is not True:
        errors.append("WARM_SNAPSHOT_NOT_READY")
    if source.get("status") != "OK" or source.get("validation_status") != "PASS":
        errors.append("GATEWAY_VALIDATION_FAILED")
    if source.get("freshness_status") != "PASS":
        errors.append("GATEWAY_FRESHNESS_FAILED")
    expected_market = "OTC" if symbol.endswith("-OTC") else "REAL"
    if source.get("symbol_requested") != symbol or source.get("market_type") != expected_market:
        errors.append("SYMBOL_OR_MARKET_PROVENANCE_MISMATCH")
    if source.get("source") != LIVE_SOURCE:
        errors.append("SOURCE_UNVERIFIED")
    if source.get("cache_used") is not True or source.get("read_only") is not True:
        errors.append("READONLY_STREAM_PROVENANCE_INVALID")
    if source.get("stream_fresh") is not True or stream_age is None or stream_age > M1_MAX_AGE_SECONDS:
        errors.append("LIVE_STREAM_NOT_FRESH")
    if len(rows) < min_raw:
        errors.append(f"INSUFFICIENT_CANDLES:{len(rows)}<{min_raw}")
    if len(closed) < min_closed:
        errors.append(f"INSUFFICIENT_CLOSED_CANDLES:{len(closed)}<{min_closed}")
    if age is None or age > max_age:
        errors.append("CLOSED_CANDLE_STALE")

    return {
        "candles": [row for _, row in (rows if timeframe == "m1" else closed)],
        "source": source.get("source"), "status": "ok" if not errors else "blocked",
        "reason": ";".join(errors) if errors else None,
        "read_only": source.get("read_only") is True,
        "cache_used": source.get("cache_used"),
        "provider_cache_used": source.get("cache_used"),
        "stream_fresh": source.get("stream_fresh") is True,
        "stream_update_age_seconds": stream_age,
        "observed_timestamp": observed, "observed_at_utc": _iso(observed),
        "final_completed_timestamp": latest,
        "final_completed_candle": closed[-1][1] if closed else None,
        "latest_completed_candle_close_utc": _iso(latest + interval) if latest is not None else None,
        "closed_candle_count": len(closed),
        "closed_candle_age_seconds": round(age, 3) if age is not None else None,
        "provider_candles_received": len(rows),
        "validation_status": source.get("validation_status"),
        "freshness_status": source.get("freshness_status"),
    }


def build_warm_timing(snapshot: dict[str, Any], symbols: list[str], *, now: float | None = None) -> dict[str, Any]:
    """Build final timing only from an already-running, provenance-checked stream.

    This function never starts a collector or falls back to stale/historical bars.
    Each pair is isolated: invalid timing blocks that pair, not other symbols.
    """
    observed = float(now if now is not None else time.time())
    result: dict[str, Any] = {
        "observed_at_utc": _iso(observed), "observed_timestamp": observed,
        "symbols": {}, "source": LIVE_SOURCE, "read_only": True,
        "execution_allowed": False, "cache_used": True,
        "fetch_mode": "validated_existing_live_stream_snapshot",
    }
    errors: list[str] = []
    for symbol in symbols:
        m1 = _lane(snapshot, symbol, "m1", 60, M1_MIN_HISTORY, 50, M1_MAX_AGE_SECONDS, now=observed)
        m5 = _lane(snapshot, symbol, "m5", 300, M5_MIN_CLOSED, M5_MIN_CLOSED, M5_MAX_AGE_SECONDS, now=observed)
        status = "ok" if m1["status"] == "ok" and m5["status"] == "ok" else "blocked"
        result["symbols"][symbol] = {"m1": m1, "m5": m5, "status": status}
        for tf, lane in (("m1", m1), ("m5", m5)):
            if lane["reason"]:
                errors.append(f"{symbol}:{tf}:{lane['reason']}")
    result["validation"] = {"ok": not errors, "errors": errors, "symbols": list(symbols)}
    return result
