"""Delivery-validity rules: an official signal must never arrive expired.

Evidence (2026-12-16 incident): EURGBP entry planned for 17:47:30 BRT in a
report timestamped 17:45:56 BRT (94s of lead) was delivered to Aline after
17:47:30. Post-report latency therefore exceeded 94s: report write, issue
summary/comment, the 30-45s polling interval of the delivery worker, and
chat processing. Planning lead must cover that whole path with margin:

- SIGNAL_MIN_LEAD_SECONDS (default 150, clamped [120, 240]): minimum time
  between planning the entry and the entry second itself. Recalibrated
  2026-12-17 with the ready scan image: full pipeline measured ~2min and
  report age at publication was 1s, so post-planning delivery (summary ->
  issue -> <=45s poll -> chat) fits in 150s with margin, while a longer
  lead only ages the analysis. Env may raise it to 240s; never below 120s.
- SIGNAL_PUBLICATION_MARGIN_SECONDS (default 90, clamped [60, 300]):
  at the last publication checkpoint (report write and issue summary),
  the entry must still be at least this far in the future, otherwise the
  signal is recorded as expired (SIGNAL_EXPIRED_BEFORE_DELIVERY) and is
  never published as actionable. 90s covers poll (<=45s) + delivery
  processing with the measured 1s report age.
- FOREX_SETUP_VALIDITY_SECONDS (default 900, clamped [300, 3600]): a Forex
  Supreme setup is valid for one M15 execution candle (900s) from
  evaluation; after that, or with less than the publication margin left,
  it expires to AGUARDAR instead of being delivered stale.

All rules are fail-closed: unknown entry/validity timestamps expire.
Read-only; nothing here enables execution.
"""
from __future__ import annotations

import os
from typing import Any

EXPIRED_REASON = "SIGNAL_EXPIRED_BEFORE_DELIVERY"


def _clamped_env(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def min_lead_seconds() -> float:
    return _clamped_env("SIGNAL_MIN_LEAD_SECONDS", 150.0, 120.0, 240.0)


def publication_margin_seconds() -> float:
    return _clamped_env("SIGNAL_PUBLICATION_MARGIN_SECONDS", 90.0, 60.0, 300.0)


def forex_validity_seconds() -> float:
    return _clamped_env("FOREX_SETUP_VALIDITY_SECONDS", 900.0, 300.0, 3600.0)


def delivery_check(deadline_epoch: Any, now_epoch: float,
                   margin_seconds: float | None = None) -> dict[str, Any]:
    """Valid only if deadline is known and >= margin in the future."""
    margin = publication_margin_seconds() if margin_seconds is None else float(margin_seconds)
    try:
        deadline = float(deadline_epoch) if deadline_epoch is not None else None
    except (TypeError, ValueError):
        deadline = None
    if deadline is None:
        return {"valid": False, "remaining_seconds": None,
                "margin_seconds": margin, "reason": EXPIRED_REASON}
    remaining = deadline - float(now_epoch)
    valid = remaining >= margin
    return {"valid": valid, "remaining_seconds": round(remaining, 3),
            "margin_seconds": margin,
            "reason": None if valid else EXPIRED_REASON}
