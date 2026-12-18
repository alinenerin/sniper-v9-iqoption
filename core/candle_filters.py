"""Advisory candle filters ported from Aline's legacy repositories.

Marubozu / wick-rejection / EMA-cascade / payout checks come from
``trader-analysis-api`` (``core/sniper_filters.py``). They are measured
evidence only: nothing here approves, vetoes, or scores a signal. The scan
report attaches the structured output per analysis so its predictive value
can be measured. Since 2026-12-18 the marubozu detection also feeds the
separate inconsistency veto in ``core.inconsistency_veto`` (opposing
marubozu plus opposing short momentum); this module itself stays advisory.

Pure functions over plain candle dicts (open/high/low/close), no I/O,
read-only, ``execution_allowed`` is always False.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

MARUBOZU_BODY_RATIO = 0.90          # body >= 90% of the candle range
WICK_REJECTION_RATIO = 0.35         # wick >= 35% of range (legacy: 35-40%)
EMA_PERIODS = (7, 9, 21, 50, 200)  # legacy cascade
PAYOUT_MINIMUM_PERCENT = 80.0


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _valid_candles(candles: Iterable[Any] | None) -> list[dict[str, float]]:
    rows: list[dict[str, float]] = []
    for candle in candles or []:
        if not isinstance(candle, Mapping):
            continue
        values = {key: _num(candle.get(key)) for key in ("open", "high", "low", "close")}
        if any(value is None for value in values.values()):
            continue
        if values["high"] < max(values["open"], values["close"]):  # type: ignore[operator]
            continue
        if values["low"] > min(values["open"], values["close"]):  # type: ignore[operator]
            continue
        rows.append({key: float(value) for key, value in values.items()})  # type: ignore[arg-type]
    return rows


def marubozu(candle: Mapping[str, Any] | None) -> dict[str, Any]:
    """Detect a marubozu: body dominating the range, minimal wicks."""
    rows = _valid_candles([candle] if candle else [])
    if not rows:
        return {"detected": False, "direction": None, "body_ratio": None,
                "status": "insufficient_data"}
    row = rows[0]
    candle_range = row["high"] - row["low"]
    if candle_range <= 0:
        return {"detected": False, "direction": None, "body_ratio": None,
                "status": "zero_range"}
    body = abs(row["close"] - row["open"])
    ratio = body / candle_range
    detected = ratio >= MARUBOZU_BODY_RATIO and body > 0
    direction = None
    if detected:
        direction = "CALL" if row["close"] > row["open"] else "PUT"
    return {"detected": detected, "direction": direction,
            "body_ratio": round(ratio, 4), "status": "ok"}


def wick_rejection(candle: Mapping[str, Any] | None) -> dict[str, Any]:
    """Detect rejection wicks: a long wick against the candle direction.

    A long upper wick means buyers were rejected (PUT evidence); a long
    lower wick means sellers were rejected (CALL evidence).
    """
    rows = _valid_candles([candle] if candle else [])
    if not rows:
        return {"detected": False, "direction": None, "upper_wick_ratio": None,
                "lower_wick_ratio": None, "status": "insufficient_data"}
    row = rows[0]
    candle_range = row["high"] - row["low"]
    if candle_range <= 0:
        return {"detected": False, "direction": None, "upper_wick_ratio": None,
                "lower_wick_ratio": None, "status": "zero_range"}
    upper = (row["high"] - max(row["open"], row["close"])) / candle_range
    lower = (min(row["open"], row["close"]) - row["low"]) / candle_range
    direction = None
    if upper >= WICK_REJECTION_RATIO and upper > lower:
        direction = "PUT"
    elif lower >= WICK_REJECTION_RATIO and lower > upper:
        direction = "CALL"
    return {"detected": direction is not None, "direction": direction,
            "upper_wick_ratio": round(upper, 4),
            "lower_wick_ratio": round(lower, 4), "status": "ok"}


def _ema(values: Sequence[float], period: int) -> float | None:
    if len(values) < period:
        return None
    multiplier = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for value in values[period:]:
        ema = (value - ema) * multiplier + ema
    return ema


def ema_cascade(candles: Iterable[Any] | None,
                periods: Sequence[int] = EMA_PERIODS) -> dict[str, Any]:
    """EMA 7/9/21/50/200 cascade alignment and strength (x/4 adjacent pairs).

    With fewer closes than the longest period the cascade degrades to the
    periods that can be computed and reports ``partial``; it never invents
    the missing EMAs.
    """
    closes = [row["close"] for row in _valid_candles(candles)]
    emas: dict[str, float | None] = {}
    for period in periods:
        value = _ema(closes, period)
        emas[f"ema{period}"] = round(value, 8) if value is not None else None
    available = [emas[f"ema{period}"] for period in periods
                 if emas[f"ema{period}"] is not None]
    if len(available) < 2:
        return {"aligned": False, "strength": 0, "max_strength": len(periods) - 1,
                "direction": None, "emas": emas, "closes_used": len(closes),
                "status": "insufficient_data"}
    call_pairs = sum(1 for a, b in zip(available, available[1:]) if a > b)  # type: ignore[operator]
    put_pairs = sum(1 for a, b in zip(available, available[1:]) if a < b)  # type: ignore[operator]
    pairs = len(available) - 1
    if call_pairs == pairs:
        direction, strength = "CALL", call_pairs
    elif put_pairs == pairs:
        direction, strength = "PUT", put_pairs
    elif call_pairs > put_pairs:
        direction, strength = "CALL", call_pairs
    elif put_pairs > call_pairs:
        direction, strength = "PUT", put_pairs
    else:
        direction, strength = None, max(call_pairs, put_pairs)
    return {"aligned": strength == pairs and direction is not None,
            "strength": strength, "max_strength": len(periods) - 1,
            "direction": direction, "emas": emas, "closes_used": len(closes),
            "status": "ok" if len(available) == len(periods) else "partial"}


def payout_ok(payout: Any, minimum: float = PAYOUT_MINIMUM_PERCENT) -> bool | None:
    """True/False when payout is known, None (unknown) when it is not.

    Accepts percent (85) or fraction (0.85) forms. Unknown never blocks:
    callers must treat None as no evidence, not as failure.
    """
    value = _num(payout)
    if value is None or value <= 0:
        return None
    percent = value * 100.0 if value <= 1.5 else value
    return percent >= minimum


def evaluate_candle_filters(candles: Iterable[Any] | None,
                            payout: Any = None) -> dict[str, Any]:
    """Structured advisory evidence for one symbol's recent candles.

    Marubozu/wick use the most recent valid candle; the EMA cascade uses
    every close provided. Advisory only: ``affects_approval`` is False.
    """
    rows = _valid_candles(candles)
    last = rows[-1] if rows else None
    return {
        "marubozu": marubozu(last),
        "wick_rejection": wick_rejection(last),
        "ema_cascade": ema_cascade(rows),
        "payout_ok": payout_ok(payout),
        "payout": _num(payout),
        "candles_used": len(rows),
        "advisory": True,
        "affects_approval": False,
        "read_only": True,
        "execution_allowed": False,
    }
