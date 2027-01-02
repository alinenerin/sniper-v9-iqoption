"""Read-only market-data contract shared by Gateway and data-only tests."""
from __future__ import annotations
import math, time
from dataclasses import dataclass, asdict
from typing import Any

MINIMUMS = {60: 120, 300: 30}
TIMEFRAME_NAMES = {60: "M1", 300: "M5"}


def aggregate_m1_to_m3(rows: Any, *, now: float | None = None,
                       required: int = 120) -> list[dict[str, Any]]:
    """Aggregate complete, aligned provider M1 candles into M3 bars.

    No price is interpolated: a bar is emitted only when its three expected
    one-minute candles are present and its 3-minute interval has closed.
    """
    observed = time.time() if now is None else float(now)
    groups: dict[int, list[dict[str, Any]]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            stamp = float(row.get("timestamp"))
            if stamp > 10_000_000_000:
                stamp /= 1000.0
            if not math.isfinite(stamp) or stamp <= 0:
                continue
            bucket = int(stamp // 180) * 180
            if bucket + 180 > observed:
                continue
            groups.setdefault(bucket, []).append(row)
        except (TypeError, ValueError, OverflowError):
            continue

    aggregated: list[dict[str, Any]] = []
    for bucket, items in sorted(groups.items()):
        items.sort(key=lambda x: float(x["timestamp"]) / (1000.0 if float(x["timestamp"]) > 10_000_000_000 else 1.0))
        normalized_stamps = []
        for item in items:
            stamp = float(item["timestamp"])
            normalized_stamps.append(stamp / 1000.0 if stamp > 10_000_000_000 else stamp)
        expected = [bucket, bucket + 60, bucket + 120]
        if len(items) != 3 or any(abs(a - b) > 2 for a, b in zip(normalized_stamps, expected)):
            continue
        try:
            opens = [float(x["open"]) for x in items]
            highs = [float(x["high"]) for x in items]
            lows = [float(x["low"]) for x in items]
            closes = [float(x["close"]) for x in items]
            volumes = [float(x.get("volume") or 0) for x in items]
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(v) for v in opens + highs + lows + closes + volumes):
            continue
        aggregated.append({
            "symbol": items[0].get("symbol"), "timeframe": "M3",
            "timestamp": float(bucket), "open": opens[0],
            "high": max(highs), "low": min(lows), "close": closes[-1],
            "volume": sum(volumes),
        })
    return aggregated[-max(1, int(required)):]


class CandleContractError(ValueError):
    """Strict candle-contract failure used by provider-neutral consumers."""


def normalize_and_validate(rows: Any, symbol: str, interval_seconds: int) -> list[dict[str, Any]]:
    """Normalize valid provider candles without repairing or reordering them."""
    interval_seconds = int(interval_seconds)
    if not isinstance(rows, list):
        raise CandleContractError(f"CANDLES_NOT_LIST:{symbol}:{interval_seconds}")
    out: list[dict[str, Any]] = []
    seen: set[float] = set()
    previous: float | None = None

    def number(raw: dict[str, Any], name: str, index: int, *aliases: str) -> float:
        value = raw.get(name)
        if value is None:
            for alias in aliases:
                value = raw.get(alias)
                if value is not None:
                    break
        if value is None or isinstance(value, bool):
            raise CandleContractError(f"MISSING_{name}:{symbol}:{index}")
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise CandleContractError(f"INVALID_{name}:{symbol}:{index}") from exc
        if not math.isfinite(parsed):
            raise CandleContractError(f"NONFINITE_{name}:{symbol}:{index}")
        return parsed

    for index, raw in enumerate(rows):
        if not isinstance(raw, dict):
            raise CandleContractError(f"CANDLE_NOT_OBJECT:{symbol}:{index}")
        timestamp = number(raw, "timestamp", index, "from", "time")
        if timestamp > 10_000_000_000:
            timestamp /= 1000.0
        if timestamp <= 0:
            raise CandleContractError(f"INVALID_TIMESTAMP:{symbol}:{index}")
        opened = number(raw, "open", index)
        high = number(raw, "high", index, "max")
        low = number(raw, "low", index, "min")
        close = number(raw, "close", index)
        if min(opened, high, low, close) <= 0:
            raise CandleContractError(f"NONPOSITIVE_OHLC:{symbol}:{index}")
        if high < max(opened, close, low) or low > min(opened, close, high):
            raise CandleContractError(f"INVALID_OHLC:{symbol}:{index}")
        key = round(timestamp, 6)
        if key in seen:
            raise CandleContractError(f"DUPLICATE_TIMESTAMP:{symbol}:{index}")
        if previous is not None and timestamp <= previous:
            raise CandleContractError(f"NOT_CHRONOLOGICAL:{symbol}:{index}")
        seen.add(key)
        previous = timestamp
        volume_raw = raw.get("volume", 0)
        if volume_raw is None:
            volume_raw = 0
        if isinstance(volume_raw, bool):
            raise CandleContractError(f"INVALID_volume:{symbol}:{index}")
        try:
            volume = float(volume_raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise CandleContractError(f"INVALID_volume:{symbol}:{index}") from exc
        if not math.isfinite(volume):
            raise CandleContractError(f"NONFINITE_volume:{symbol}:{index}")
        if volume < 0:
            raise CandleContractError(f"NEGATIVE_volume:{symbol}:{index}")
        out.append({"symbol": symbol,
                    "timeframe": TIMEFRAME_NAMES.get(interval_seconds, f"M{interval_seconds // 60}"),
                    "timestamp": timestamp, "open": opened, "high": high,
                    "low": low, "close": close, "volume": volume})
    return out


def _timestamp_seconds(row: Any) -> float | None:
    if not isinstance(row, dict):
        return None
    try:
        stamp = float(row.get("timestamp"))
        if stamp > 10_000_000_000:
            stamp /= 1000.0
        return stamp if math.isfinite(stamp) and stamp > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def closed_candles(rows: Any, interval_seconds: int, *, now: float | None = None,
                   clock_skew_seconds: float = 1.0) -> list[dict[str, Any]]:
    """Return provider bars whose interval has ended; never confirm a forming bar."""
    observed = time.time() if now is None else float(now)
    interval = int(interval_seconds)
    if interval <= 0 or not isinstance(rows, list):
        return []
    result = []
    for row in rows:
        stamp = _timestamp_seconds(row)
        if stamp is None or stamp + interval > observed + float(clock_skew_seconds):
            continue
        normalized = dict(row)
        normalized["timestamp"] = stamp
        result.append(normalized)
    result.sort(key=lambda item: float(item["timestamp"]))
    return result


def freshness(rows: Any, max_age_seconds: int | float = 900,
              now: float | None = None) -> tuple[bool, float | None]:
    """Return freshness and age for the latest normalized candle."""
    if not rows or not isinstance(rows[-1], dict) or not _num(rows[-1].get("timestamp")):
        return False, None
    age = (time.time() if now is None else float(now)) - float(rows[-1]["timestamp"])
    return age <= float(max_age_seconds), age


def validate_snapshot_freshness(symbols: Any, *, now: float | None = None,
                                max_m1_age_seconds: float = 120,
                                max_m5_close_age_seconds: float = 300,
                                max_m1_skew_seconds: float = 120,
                                max_m5_skew_seconds: float = 300,
                                min_m5_closed: int = 30) -> dict[str, Any]:
    """Fail closed unless every symbol has fresh, aligned M1 and closed M5 bars."""
    observed = time.time() if now is None else float(now)
    if not isinstance(symbols, dict) or not symbols:
        return {"ok": False, "errors": ["NO_SYMBOL_SNAPSHOTS"], "symbols": {}}
    details: dict[str, Any] = {}
    errors: list[str] = []
    m1_stamps: list[float] = []
    m5_close_stamps: list[float] = []
    for symbol, data in symbols.items():
        data = data if isinstance(data, dict) else {}
        m1_payload = data.get("m1") or data.get("candles") or []
        m5_payload = data.get("m5") or data.get("m5_candles") or []
        m1_rows = m1_payload.get("candles", []) if isinstance(m1_payload, dict) else m1_payload
        m5_rows = m5_payload.get("candles", []) if isinstance(m5_payload, dict) else m5_payload
        m1_times = [stamp for row in (m1_rows if isinstance(m1_rows, list) else [])
                    if (stamp := _timestamp_seconds(row)) is not None]
        m1_latest = max(m1_times) if m1_times else None
        # Provider timestamps mark the candle start. Freshness is measured
        # from the latest CLOSED M1 candle's close (same semantics as the
        # warm-stream validator, fresh_enough and final timing): a closed
        # candle's open is normally 60-120s old, so measuring from the open
        # against a 90s limit rejected every scan starting after second 30
        # of a minute even when the stream was fresh.
        m1_closed = closed_candles(m1_rows, 60, now=observed)
        m1_latest_closed = _timestamp_seconds(m1_closed[-1]) if m1_closed else None
        m1_age = (max(0.0, observed - (m1_latest_closed + 60))
                  if m1_latest_closed is not None else None)
        m5_closed = closed_candles(m5_rows, 300, now=observed)
        m5_latest = _timestamp_seconds(m5_closed[-1]) if m5_closed else None
        m5_close_timestamp = m5_latest + 300 if m5_latest is not None else None
        m5_close_age = max(0.0, observed - m5_close_timestamp) if m5_close_timestamp is not None else None
        details[symbol] = {
            "m1_latest_timestamp": m1_latest,
            "m1_latest_closed_timestamp": m1_latest_closed,
            "m1_age_seconds": m1_age,
            "m5_closed_count": len(m5_closed),
            "m5_latest_closed_timestamp": m5_latest,
            "m5_close_age_seconds": m5_close_age,
        }
        if m1_latest is None or m1_latest_closed is None:
            errors.append(f"{symbol}:M1_MISSING")
        else:
            m1_stamps.append(m1_latest_closed)
            if m1_latest > observed + 2:
                errors.append(f"{symbol}:M1_FUTURE")
            elif m1_age is not None and m1_age > float(max_m1_age_seconds):
                errors.append(f"{symbol}:M1_STALE:{round(m1_age, 1)}s")
        if len(m5_closed) < int(min_m5_closed):
            errors.append(f"{symbol}:M5_CLOSED_INSUFFICIENT:{len(m5_closed)}<{int(min_m5_closed)}")
        elif m5_close_timestamp is not None:
            m5_close_stamps.append(m5_close_timestamp)
            if m5_close_age is not None and m5_close_age > float(max_m5_close_age_seconds):
                errors.append(f"{symbol}:M5_STALE:{round(m5_close_age, 1)}s")
    m1_spread = max(m1_stamps) - min(m1_stamps) if len(m1_stamps) > 1 else 0.0
    m5_spread = max(m5_close_stamps) - min(m5_close_stamps) if len(m5_close_stamps) > 1 else 0.0
    if len(m1_stamps) != len(symbols):
        errors.append("M1_SYMBOL_COVERAGE_INCOMPLETE")
    if len(m5_close_stamps) != len(symbols):
        errors.append("M5_SYMBOL_COVERAGE_INCOMPLETE")
    if m1_spread > float(max_m1_skew_seconds):
        errors.append(f"M1_SNAPSHOT_SKEW:{round(m1_spread, 1)}s")
    if m5_spread > float(max_m5_skew_seconds):
        errors.append(f"M5_SNAPSHOT_SKEW:{round(m5_spread, 1)}s")
    return {"ok": not errors, "errors": errors, "m1_spread_seconds": m1_spread,
            "m5_spread_seconds": m5_spread, "symbols": details,
            "read_only": True}


@dataclass
class CandleValidation:
    status: str
    reason: str | None
    received: int
    valid: int
    duplicate_count: int
    invalid_count: int
    gaps: int
    latest_timestamp: float | None
    age_seconds: float | None
    freshness_status: str
    interval: int | None = None
    timeframe: str | None = None

    def to_dict(self):
        return asdict(self)

def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))

def validate_candles(rows: Any, interval: int, required: int, now: float | None = None, max_age: int = 900,
                     symbol: str | None = None, market_type: str | None = None) -> CandleValidation:
    """Validate provider candles consistently, normalizing epoch units and OHLCV.

    Invalid rows are counted and excluded. The function never repairs prices,
    sorts away duplicate timestamps, or treats malformed data as valid.
    """
    now = time.time() if now is None else float(now)
    rows = rows if isinstance(rows, list) else []
    seen: set[float] = set()
    duplicate_count = 0
    invalid_count = 0
    valid_rows: list[dict[str, Any]] = []

    def finite_number(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) else None

    for row in rows:
        if not isinstance(row, dict):
            invalid_count += 1
            continue

        timestamp = finite_number(row.get("timestamp"))
        if timestamp is None:
            invalid_count += 1
            continue
        if timestamp > 10_000_000_000:
            timestamp /= 1000.0
        if timestamp <= 0 or timestamp > now + 60:
            invalid_count += 1
            continue

        values = {name: finite_number(row.get(name)) for name in ("open", "high", "low", "close")}
        if any(value is None or value <= 0 for value in values.values()):
            invalid_count += 1
            continue
        opened = values["open"]
        high = values["high"]
        low = values["low"]
        close = values["close"]
        if high < max(opened, close, low) or low > min(opened, close, high):
            invalid_count += 1
            continue

        volume_raw = row.get("volume", 0)
        volume = finite_number(0 if volume_raw is None else volume_raw)
        if volume is None or volume < 0:
            invalid_count += 1
            continue

        key = round(timestamp, 6)
        if key in seen:
            duplicate_count += 1
            continue
        seen.add(key)
        normalized = dict(row)
        normalized.update({
            "timestamp": timestamp,
            "open": opened,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        })
        valid_rows.append(normalized)

    ordered = sorted(valid_rows, key=lambda item: item["timestamp"])
    gaps = 0
    interval = int(interval)
    tolerance = max(2.0, interval * 0.25)
    for previous, current in zip(ordered, ordered[1:]):
        delta = current["timestamp"] - previous["timestamp"]
        if delta < interval - tolerance or delta > interval + tolerance:
            gaps += 1

    latest = ordered[-1]["timestamp"] if ordered else None
    age = max(0.0, now - latest) if latest is not None else None
    freshness = "PASS" if age is not None and age <= max_age else "STALE" if age is not None else "ERROR"
    minimum = int(required or MINIMUMS.get(interval, 0))
    reason = None
    status = "PASS"
    if len(ordered) < minimum:
        status, reason = "INSUFFICIENT_DATA", f"{len(ordered)}<{minimum}"
    elif invalid_count or duplicate_count:
        status, reason = "INVALID", "invalid_or_duplicate_candles"
    elif freshness != "PASS":
        status, reason = "STALE", "freshness_failed"
    return CandleValidation(status, reason, len(rows), len(ordered), duplicate_count,
                            invalid_count, gaps, latest, age, freshness,
                            interval=interval, timeframe=TIMEFRAME_NAMES.get(interval))


def snapshot_id(payload: Any) -> str:
    """Stable identifier binding every analysis artifact to one market snapshot."""
    import hashlib, json
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
