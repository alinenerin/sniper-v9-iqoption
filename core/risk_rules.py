"""Hypothetical risk rules for outcome tracking / paper evaluation.

Ported from the legacy sniper-v12 risk rules: daily stop after 4 losses,
30-minute pause after 3 consecutive losses, 120-second cooldown per pair,
and one open position at a time. These evaluate a *hypothetical* history
of signal outcomes so the exact-entry-second hypothesis and signal quality
can be measured realistically. They are not wired into signal approval
and there is no execution path: ``execution_allowed`` is always False.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

DAILY_LOSS_LIMIT = 4
CONSECUTIVE_LOSS_LIMIT = 3
CONSECUTIVE_PAUSE_SECONDS = 30 * 60
PAIR_COOLDOWN_SECONDS = 120
# Hypothetical position lifetime used for the one-at-a-time rule when an
# outcome has no explicit close time: the official M3 expiry window.
DEFAULT_POSITION_SECONDS = 180


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _normalise(history: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in history or []:
        if not isinstance(item, Mapping):
            continue
        outcome = str(item.get("outcome") or "").strip().lower()
        if outcome not in {"win", "loss"}:
            continue
        stamp = _epoch(item.get("timestamp", item.get("time_utc")))
        if stamp is None:
            continue
        close_stamp = _epoch(item.get("close_timestamp", item.get("close_time_utc")))
        rows.append({
            "timestamp": stamp,
            "close_timestamp": close_stamp if close_stamp is not None
                               else stamp + DEFAULT_POSITION_SECONDS,
            "symbol": str(item.get("symbol") or "").upper(),
            "outcome": outcome,
        })
    rows.sort(key=lambda row: row["timestamp"])
    return rows


def evaluate_risk_rules(history: Iterable[Mapping[str, Any]] | None,
                        symbol: str,
                        at: Any = None) -> dict[str, Any]:
    """Would a new hypothetical signal for ``symbol`` be allowed at ``at``?

    Returns every rule's state plus the combined verdict and reasons.
    ``at`` accepts epoch seconds, a datetime, or an ISO-8601 string.
    """
    moment = _epoch(at)
    if moment is None:
        moment = datetime.now(timezone.utc).timestamp()
    rows = [row for row in _normalise(history) if row["timestamp"] <= moment]
    reasons: list[str] = []

    # Daily stop: losses on the same UTC calendar day as the candidate.
    candidate_day = datetime.fromtimestamp(moment, timezone.utc).date()
    daily_losses = sum(
        1 for row in rows
        if row["outcome"] == "loss"
        and datetime.fromtimestamp(row["timestamp"], timezone.utc).date()
        == candidate_day
    )
    daily_stop = daily_losses >= DAILY_LOSS_LIMIT
    if daily_stop:
        reasons.append("DAILY_LOSS_LIMIT_REACHED")

    # Consecutive-loss pause: last N outcomes all losses and the pause
    # window since the last of them has not elapsed yet.
    tail = rows[-CONSECUTIVE_LOSS_LIMIT:]
    streak = len(tail) == CONSECUTIVE_LOSS_LIMIT and all(
        row["outcome"] == "loss" for row in tail)
    pause_until = (tail[-1]["timestamp"] + CONSECUTIVE_PAUSE_SECONDS
                   if streak else None)
    consecutive_pause = bool(streak and pause_until is not None
                             and moment < pause_until)
    if consecutive_pause:
        reasons.append("CONSECUTIVE_LOSS_PAUSE")

    # Per-pair cooldown since the last hypothetical signal on this symbol.
    wanted = str(symbol or "").upper()
    same_pair = [row for row in rows if row["symbol"] == wanted]
    cooldown_until = (same_pair[-1]["timestamp"] + PAIR_COOLDOWN_SECONDS
                      if same_pair else None)
    pair_cooldown = bool(cooldown_until is not None and moment < cooldown_until)
    if pair_cooldown:
        reasons.append("PAIR_COOLDOWN_ACTIVE")

    # One open hypothetical position at a time (any symbol).
    open_positions = [row for row in rows
                      if row["timestamp"] <= moment < row["close_timestamp"]]
    position_open = bool(open_positions)
    if position_open:
        reasons.append("POSITION_ALREADY_OPEN")

    return {
        "allowed": not reasons,
        "reasons": reasons,
        "symbol": wanted,
        "daily_losses": daily_losses,
        "daily_loss_limit": DAILY_LOSS_LIMIT,
        "daily_stop_active": daily_stop,
        "consecutive_loss_streak": streak,
        "consecutive_pause_active": consecutive_pause,
        "pause_until_epoch": pause_until if consecutive_pause else None,
        "pair_cooldown_active": pair_cooldown,
        "cooldown_until_epoch": cooldown_until if pair_cooldown else None,
        "open_position": position_open,
        "history_considered": len(rows),
        "hypothetical_only": True,
        "affects_approval": False,
        "read_only": True,
        "execution_allowed": False,
    }
