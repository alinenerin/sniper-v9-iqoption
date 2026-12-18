"""Inconsistency veto for official binary/OTC signals (read-only).

Authorized by Aline on 2026-12-18 after the AUDUSD PUT official signal
(entry 08:22:24, M3 close 08:25:00 America/Sao_Paulo) lost while the last
closed M1 candle was a CALL marubozu and short momentum was already rising
against the PUT. The candle filters were advisory only, so that visible
inconsistency neither vetoed nor penalized the signal.

Rule (positive evidence of BOTH conditions together, nothing else):
1. The last CLOSED M1 candle is a marubozu opposite to the signal direction
   (existing detection in ``core.candle_filters``: body >= 90% of range),
   with relevant size: body >= 50% of the median range of the recent closed
   M1 candles (window of ~20), so a minuscule noise candle cannot veto.
2. Short close-to-close momentum opposes the direction on BOTH horizons:
   3 closed candles AND 5 closed candles (PUT: momentum > 0;
   CALL: momentum < 0).

Missing or insufficient evidence never blocks: absence of data is not an
inconsistency. This module only measures; the scan report applies the veto
to approval/actionability and records the blocked signal in shadow so its
hypothetical outcome can be measured later. No order path exists here:
``execution_allowed`` is always False.
"""
from __future__ import annotations

import statistics
from typing import Any, Iterable, Mapping

from core.candle_filters import marubozu

INCONSISTENCY_VETO_CODE = "INCONSISTENCY_OPPOSING_MARUBOZU_MOMENTUM"
MEDIAN_RANGE_WINDOW = 20
MIN_CLOSED_CANDLES = 10
MIN_BODY_FRACTION_OF_MEDIAN_RANGE = 0.5
MOMENTUM_HORIZONS = (3, 5)

_OPPOSITE = {"CALL": "PUT", "PUT": "CALL"}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _valid_closed_rows(candles: Iterable[Any] | None) -> list[dict[str, float]]:
    """Valid OHLC rows in chronological order; caller supplies closed bars."""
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
        row = {key: float(value) for key, value in values.items()}  # type: ignore[arg-type]
        stamp = _num(candle.get("timestamp"))
        if stamp is not None:
            row["timestamp"] = stamp
        rows.append(row)
    if rows and all("timestamp" in row for row in rows):
        rows.sort(key=lambda row: row["timestamp"])
    return rows


def evaluate_inconsistency_veto(
    closed_candles: Iterable[Any] | None,
    direction: Any,
    *,
    window: int = MEDIAN_RANGE_WINDOW,
    min_body_fraction: float = MIN_BODY_FRACTION_OF_MEDIAN_RANGE,
) -> dict[str, Any]:
    """Measure the inconsistency veto evidence for one signal direction.

    ``closed_candles`` must contain only closed M1 bars (the scan report
    filters forming bars out before calling). Returns ``vetoed=True`` only
    with positive evidence of both conditions; every other outcome --
    aligned evidence, partial evidence, or insufficient data -- is
    ``vetoed=False``.
    """
    signal_direction = str(direction or "").strip().upper()
    base: dict[str, Any] = {
        "vetoed": False,
        "code": None,
        "status": "insufficient_data",
        "direction": signal_direction if signal_direction in _OPPOSITE else None,
        "marubozu": None,
        "momentum_3": None,
        "momentum_5": None,
        "candles_used": 0,
        "read_only": True,
        "execution_allowed": False,
    }
    if signal_direction not in _OPPOSITE:
        base["status"] = "direction_not_binary"
        return base

    rows = _valid_closed_rows(closed_candles)
    base["candles_used"] = len(rows)
    # Momentum over 5 candles needs 6 closes; the median-range relevance
    # check needs a minimally meaningful recent window. Below that the
    # evidence is insufficient and must not block anything.
    if len(rows) < max(MIN_CLOSED_CANDLES, max(MOMENTUM_HORIZONS) + 1):
        return base

    last = rows[-1]
    detection = marubozu(last)
    body = abs(last["close"] - last["open"])
    candle_range = last["high"] - last["low"]
    recent_ranges = [row["high"] - row["low"] for row in rows[-max(1, int(window)):]]
    median_range = statistics.median(recent_ranges) if recent_ranges else 0.0
    relevant = bool(median_range > 0 and body >= float(min_body_fraction) * median_range)
    base["marubozu"] = {
        **detection,
        "body": round(body, 10),
        "range": round(candle_range, 10),
        "median_range": round(median_range, 10),
        "body_to_median_range": (
            round(body / median_range, 4) if median_range > 0 else None
        ),
        "relevant_size": relevant,
        "last_closed_timestamp": last.get("timestamp"),
    }

    closes = [row["close"] for row in rows]
    momentum = {
        horizon: round(closes[-1] - closes[-1 - horizon], 10)
        for horizon in MOMENTUM_HORIZONS
    }
    base["momentum_3"] = momentum[3]
    base["momentum_5"] = momentum[5]
    base["status"] = "ok"

    opposing_marubozu = bool(
        detection.get("detected") is True
        and detection.get("direction") == _OPPOSITE[signal_direction]
        and relevant
    )
    if signal_direction == "PUT":
        opposing_momentum = momentum[3] > 0 and momentum[5] > 0
    else:
        opposing_momentum = momentum[3] < 0 and momentum[5] < 0

    if opposing_marubozu and opposing_momentum:
        base["vetoed"] = True
        base["code"] = INCONSISTENCY_VETO_CODE
    return base
