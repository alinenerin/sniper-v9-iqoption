"""Read-only dynamic sniper timing; no order or quote selection."""
from __future__ import annotations
import time
from datetime import datetime
from zoneinfo import ZoneInfo
BRT = ZoneInfo("America/Sao_Paulo")
TIMEFRAME_SECONDS = {"M1": 60, "M3": 180}

def plan_sniper_window(epoch: float | None = None, timeframe: str = "M1", minimum_lead: int = 120,
                       expiration_timeframe: str | None = None) -> dict:
    now = time.time() if epoch is None else float(epoch)
    entry_tf_name = str(timeframe).upper()
    tf = TIMEFRAME_SECONDS.get(entry_tf_name)
    expiry_tf_name = str(expiration_timeframe or entry_tf_name).upper()
    expiry_tf = TIMEFRAME_SECONDS.get(expiry_tf_name)
    # The established standard plan remains a 120-second lead. The explicitly
    # isolated sniper lane may request a 5-second lead for its next M1 boundary.
    if tf is None or expiry_tf is None or minimum_lead < 5 or (minimum_lead < 120 and not (entry_tf_name == "M1" and expiry_tf_name == "M3")):
        return {"valid": False, "reason": "UNSUPPORTED_TIMEFRAME_OR_LEAD", "execution_allowed": False}
    entry = ((int(now + minimum_lead) + tf - 1) // tf) * tf
    lead = entry - now
    return {
        "valid": lead >= minimum_lead,
        "timeframe": entry_tf_name, "timeframe_seconds": tf,
        "lead_time_seconds": round(lead, 3), "minimum_lead_seconds": minimum_lead,
        "entry_timestamp": entry, "exact_second": 0,
        "execution_sniper_at": datetime.fromtimestamp(entry, BRT).strftime("%H:%M:%S"),
        "entry_at_brt": datetime.fromtimestamp(entry, BRT).isoformat(),
        "expiration_timeframe": expiry_tf_name,
        "expiration_duration_seconds": expiry_tf, "expiry_timestamp": entry + expiry_tf,
        "execution_allowed": False,
    }

def next_candle_start(epoch: float | None = None, timeframe_seconds: int = 60) -> float:
    now = time.time() if epoch is None else epoch
    return (int(now) // timeframe_seconds + 1) * timeframe_seconds

def plan_official_entry(epoch: float | None = None, direction: str | None = None,
                        score: float | None = None, momentum_aligned: bool | None = None,
                        stream_age_seconds: float | None = None) -> dict:
    """Plan the official entry second inside the formation candle.

    The entry second is calculated deterministically from the evidence, never
    fixed at the candle boundary and never random:

    - Anchor: second 42 of the formation candle (neutral evidence).
    - Score: >=90 -> -18s, >=85 -> -12s, >=80 -> -6s, >=75 -> 0s,
      below 75 -> +8s, unknown -> +5s. Stronger setups enter earlier.
    - Momentum aligned with direction -> -8s; against -> +12s; unknown -> +4s.
    - Stream age: <=5s -> -4s, <=15s -> 0s, <=45s -> +6s, older/unknown -> +10s.
      Fresher data can be trusted earlier in the candle.
    - Result clamped to [5, 50] so entry stays inside the formation candle
      with confirmation room and never at the noisy boundary second.

    Formation candle is the next M1 boundary at least 5s ahead; expiry is the
    M3 close, formation + 180s. Read-only: execution_allowed is always False.
    """
    now = time.time() if epoch is None else float(epoch)
    basis: dict = {"anchor_second": 42, "direction": str(direction or "").upper() or None}
    second = 42
    try:
        numeric_score = float(score) if score is not None else None
    except (TypeError, ValueError):
        numeric_score = None
    if numeric_score is None:
        score_adj = 5
    elif numeric_score >= 90:
        score_adj = -18
    elif numeric_score >= 85:
        score_adj = -12
    elif numeric_score >= 80:
        score_adj = -6
    elif numeric_score >= 75:
        score_adj = 0
    else:
        score_adj = 8
    basis["score"] = numeric_score
    basis["score_adjustment_seconds"] = score_adj
    second += score_adj
    if momentum_aligned is True:
        momentum_adj = -8
    elif momentum_aligned is False:
        momentum_adj = 12
    else:
        momentum_adj = 4
    basis["momentum_aligned"] = momentum_aligned
    basis["momentum_adjustment_seconds"] = momentum_adj
    second += momentum_adj
    try:
        stream_age = float(stream_age_seconds) if stream_age_seconds is not None else None
    except (TypeError, ValueError):
        stream_age = None
    if stream_age is None or stream_age > 45:
        stream_adj = 10
    elif stream_age <= 5:
        stream_adj = -4
    elif stream_age <= 15:
        stream_adj = 0
    else:
        stream_adj = 6
    basis["stream_age_seconds"] = stream_age
    basis["stream_adjustment_seconds"] = stream_adj
    second += stream_adj
    exact_second = max(5, min(50, int(second)))
    basis["clamped_second"] = exact_second
    formation = ((int(now + 5) + 59) // 60) * 60
    entry = formation + exact_second
    expiry = formation + 180
    return {
        "valid": entry > now,
        "timeframe": "M1", "timeframe_seconds": 60,
        "formation_timestamp": formation,
        "formation_at_brt": datetime.fromtimestamp(formation, BRT).strftime("%H:%M"),
        "entry_timestamp": entry, "exact_second": exact_second,
        "entry_second_basis": basis,
        "execution_sniper_at": datetime.fromtimestamp(entry, BRT).strftime("%H:%M:%S"),
        "entry_at_brt": datetime.fromtimestamp(entry, BRT).isoformat(),
        "expiration_timeframe": "M3",
        "expiration_duration_seconds": expiry - entry,
        "expiry_timestamp": expiry,
        "expiry_at_brt": datetime.fromtimestamp(expiry, BRT).strftime("%H:%M:%S"),
        "lead_time_seconds": round(entry - now, 3),
        "minimum_lead_seconds": 5,
        "execution_allowed": False,
    }
