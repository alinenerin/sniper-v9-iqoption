"""Forex Supreme operational plan (read-only analysis, no execution).

Implements Aline's approved Forex plan as gates over the forex book only:
weekly management, session warm-up / Safety Hour, red-news window,
H1+M15 trend (aggregated from M1/M5, fail-closed when history is short),
M15/M5 execution confirmation, EMA cascade, SMC, liquidity space, VSA,
anomaly, score >= 90, and a calculated plan (structural stop, risk %,
position size from pip value, breakeven rule, TP1/TP2). Nothing here
places orders; ``execution_allowed`` is always False. The binary book is
untouched.

Calendar: the scan report fetches scheduled events via
core.calendar_feed (ForexFactory/FairEconomy JSON, 1h cache) and passes
them in; HIGH events of the pair currencies inside the protection window
(default 30min before / 10min after, env FOREX_NEWS_BEFORE_MINUTES /
FOREX_NEWS_AFTER_MINUTES) block with RED_NEWS_PROTECTION_WINDOW. Feed
unavailable reports ``calendar_unavailable`` and BLOCKS (AGUARDAR) by
default -- unknown is never treated as safe. Set
``FOREX_NEWS_GATE=advisory`` to demote that to advisory explicitly.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from core.candle_filters import ema_cascade
from core.economic_calendar import evaluate_calendar_risk
from core.risk_rules import evaluate_forex_weekly

BRT = ZoneInfo("America/Sao_Paulo")
FOREX_SCORE_MINIMUM = 90.0
MAIN_PAIRS = ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD")
# Session windows in BRT, ported from legacy check_session().
SESSIONS = (("TOKYO", 21 * 60, 2 * 60), ("LONDON", 4 * 60, 12 * 60),
            ("NEW_YORK", 9 * 60, 17 * 60))


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if n == n and abs(n) != float("inf") else None


def _rows(candles: Iterable[Any] | None) -> list[dict[str, float]]:
    out = []
    for c in candles or []:
        if not isinstance(c, Mapping):
            continue
        vals = {k: _num(c.get(k)) for k in ("open", "high", "low", "close")}
        if any(v is None for v in vals.values()):
            continue
        ts = _num(c.get("timestamp", c.get("time", c.get("from"))))
        out.append({**vals, "timestamp": ts or 0.0})  # type: ignore[dict-item]
    return out


def check_session(at: datetime | None = None, warmup_minutes: int = 30,
                  safety_hour_minutes: int = 60) -> dict[str, Any]:
    """Session gate: weekend, warm-up and Safety Hour (legacy rules)."""
    moment = at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    br = moment.astimezone(BRT)
    if br.weekday() >= 5:
        return {"valid": False, "session": "WEEKEND", "reason": "WEEKEND_MARKET_CLOSED"}
    minute = br.hour * 60 + br.minute
    blocked = None
    for name, start, end in SESSIONS:
        since_open = (minute - start) % (24 * 60)
        length = (end - start) % (24 * 60)
        if since_open >= length:
            continue
        if since_open < warmup_minutes:
            blocked = blocked or {"valid": False, "session": name,
                "reason": f"SESSION_WARMUP:{since_open}/{warmup_minutes}min"}
        elif length - since_open <= safety_hour_minutes:
            blocked = blocked or {"valid": False, "session": name, "reason": "SAFETY_HOUR"}
        else:
            return {"valid": True, "session": name, "reason": None}
    return blocked or {"valid": False, "session": "OFF_HOURS", "reason": "OFF_HOURS"}


def aggregate_candles(candles: Iterable[Any] | None, factor: int) -> list[dict[str, float]]:
    """Aggregate consecutive candles by ``factor``; incomplete tail dropped."""
    rows = _rows(candles)
    out = []
    usable = len(rows) - (len(rows) % factor) if factor > 1 else len(rows)
    for i in range(0, usable, factor):
        chunk = rows[i:i + factor]
        out.append({"open": chunk[0]["open"], "close": chunk[-1]["close"],
                    "high": max(c["high"] for c in chunk),
                    "low": min(c["low"] for c in chunk),
                    "timestamp": chunk[0]["timestamp"]})
    return out


def _trend(candles: Sequence[Mapping[str, float]], min_candles: int = 21) -> dict[str, Any]:
    if len(candles) < min_candles:
        return {"direction": None, "status": "insufficient_data",
                "candles": len(candles), "required": min_candles}
    cascade = ema_cascade(list(candles), periods=(7, 9, 21))
    direction = cascade.get("direction")
    return {"direction": {"CALL": "BUY", "PUT": "SELL"}.get(direction or ""),
            "status": cascade.get("status"), "candles": len(candles),
            "ema_strength": cascade.get("strength")}


def pip_size(symbol: str) -> float:
    return 0.01 if str(symbol).upper().endswith("JPY") else 0.0001


def build_trade_plan(symbol: str, direction: str, candles: Iterable[Any] | None,
                     capital: float = 1000.0, risk_pct: float = 1.0,
                     pip_value_per_lot: float = 10.0,
                     spread_pips: float | None = None) -> dict[str, Any] | None:
    """Structural stop / TP1 / TP2 / breakeven / size. Plan only, no order.

    ``pip_value_per_lot`` is a parameter (default US$10 for a standard lot
    on USD-quoted pairs); it is NOT a broker quote -- confirm volume, pip
    value, margin and spread with the broker before any real operation.
    """
    rows = _rows(candles)
    if len(rows) < 20 or direction not in {"BUY", "SELL"}:
        return None
    entry = rows[-1]["close"]
    recent = rows[-20:]
    pip = pip_size(symbol)
    if direction == "BUY":
        invalidation = min(c["low"] for c in recent)
        stop = invalidation - 2 * pip
        risk_price = entry - stop
        liquidity = max(c["high"] for c in rows[-60:])
    else:
        invalidation = max(c["high"] for c in recent)
        stop = invalidation + 2 * pip
        risk_price = stop - entry
        liquidity = min(c["low"] for c in rows[-60:])
    if risk_price <= 0:
        return None
    stop_pips = risk_price / pip
    risk_amount = capital * risk_pct / 100.0
    lots = risk_amount / (stop_pips * pip_value_per_lot) if stop_pips > 0 else 0.0
    sign = 1 if direction == "BUY" else -1
    tp1 = entry + sign * 1.25 * risk_price
    tp2_candidate = liquidity
    tp2 = tp2_candidate if sign * (tp2_candidate - entry) > 1.5 * risk_price \
        else entry + sign * 2.0 * risk_price
    return {
        "entry_reference": round(entry, 5), "stop": round(stop, 5),
        "stop_pips": round(stop_pips, 1),
        "invalidation": round(invalidation, 5),
        "tp1": round(tp1, 5), "tp1_r": 1.25,
        "tp1_pips": round(abs(tp1 - entry) / pip, 1),
        "tp2": round(tp2, 5), "tp2_r": round(abs(tp2 - entry) / risk_price, 2),
        "tp2_pips": round(abs(tp2 - entry) / pip, 1),
        "risk_pct": risk_pct, "risk_amount": round(risk_amount, 2),
        "capital_reference": capital, "lots": round(lots, 3),
        "pip_size": pip, "pip_value_per_lot_assumed": pip_value_per_lot,
        "breakeven_rule": "mover para breakeven após +1R ou rompimento+reteste confirmado",
        "partial_protection_5pips": bool(stop_pips <= 10 and (spread_pips is None or spread_pips <= 2)),
        "pip_ranges_reference": {"common": "10-20", "intraday_trend": "20-30",
                                 "strong_extension": "30-50"},
        "zero_gale": True, "read_only": True, "execution_allowed": False,
    }


def evaluate_forex_supreme(analysis: Mapping[str, Any], m1_candles, m5_candles,
                           at: datetime | None = None, events=None,
                           history=None, capital: float | None = None,
                           risk_pct: float | None = None,
                           score_minimum: float | None = None) -> dict[str, Any]:
    """All Forex Supreme gates for one analysis. Fail-closed on criticals."""
    symbol = str(analysis.get("symbol") or "").upper()
    score = _num(analysis.get("score")) or 0.0
    raw_dir = str(analysis.get("direction") or "NEUTRAL").upper()
    direction = {"CALL": "BUY", "PUT": "SELL", "BUY": "BUY", "SELL": "SELL"}.get(raw_dir)
    minimum = score_minimum if score_minimum is not None else float(
        os.getenv("FOREX_SCORE_MINIMUM", FOREX_SCORE_MINIMUM))
    gates: dict[str, dict[str, Any]] = {}
    reasons: list[str] = []

    def gate(name: str, ok: bool, reason: str | None, detail: Any = None):
        gates[name] = {"passed": bool(ok), "reason": None if ok else reason, "detail": detail}
        if not ok and reason:
            reasons.append(reason)

    session = check_session(at)
    gate("session", session["valid"], session["reason"], session)

    calendar = evaluate_calendar_risk(
        events, symbol, at=at,
        before_minutes=float(os.getenv("FOREX_NEWS_BEFORE_MINUTES", "30")),
        after_minutes=float(os.getenv("FOREX_NEWS_AFTER_MINUTES", "10")))
    news_advisory = os.getenv("FOREX_NEWS_GATE", "blocking").lower() == "advisory"
    if calendar["status"] == "calendar_unavailable":
        gate("news", news_advisory, "NEWS_CALENDAR_UNAVAILABLE_AGUARDAR", calendar)
    else:
        gate("news", calendar["in_risk_window"] is False,
             "RED_NEWS_PROTECTION_WINDOW", calendar)

    m15 = aggregate_candles(m5_candles, 3) or aggregate_candles(m1_candles, 15)
    h1 = aggregate_candles(m5_candles, 12) or aggregate_candles(m1_candles, 60)
    trend_h1, trend_m15 = _trend(h1), _trend(m15)
    gate("trend_h1_m15",
         direction is not None and trend_h1["direction"] == direction
         and trend_m15["direction"] == direction,
         "H1_M15_TREND_CONFLICT_OR_INSUFFICIENT",
         {"h1": trend_h1, "m15": trend_m15})
    m5_trend = _trend(_rows(m5_candles))
    gate("execution_m15_m5",
         direction is not None and trend_m15["direction"] == direction
         and m5_trend["direction"] == direction,
         "M15_M5_EXECUTION_NOT_CONFIRMED", {"m15": trend_m15, "m5": m5_trend})

    cascade = ema_cascade(_rows(m1_candles))
    cascade_dir = {"CALL": "BUY", "PUT": "SELL"}.get(cascade.get("direction") or "")
    gate("ema_cascade", cascade.get("aligned") is True and cascade_dir == direction,
         "EMA_CASCADE_NOT_COHERENT", cascade)

    vetoes = [str(v) for v in (analysis.get("vetoes") or [])]
    components = analysis.get("components") or {}
    smc_ok = direction is not None and not any("SMC" in v for v in vetoes)
    gate("smc", smc_ok, "SMC_NOT_CONFIRMED", {"vetoes": vetoes})
    gate("vsa", not any("VSA" in v or "EXHAUSTION" in v for v in vetoes),
         "VSA_EXHAUSTION", {"vetoes": vetoes})
    anomaly = _num(analysis.get("anomaly_score")) or 0.0
    gate("anomaly", anomaly <= 85 and not any("ANOMALY" in v for v in vetoes),
         "ANOMALY_SHIELD", {"anomaly_score": anomaly})

    plan = build_trade_plan(symbol, direction or "", m1_candles,
                            capital=capital or float(os.getenv("FOREX_CAPITAL", "1000")),
                            risk_pct=risk_pct or float(os.getenv("FOREX_RISK_PCT", "1.0")))
    gate("risk_defined", plan is not None, "RISK_PLAN_UNAVAILABLE", None)
    if plan is not None:
        # Liquidity space: TP2 must have room beyond TP1.
        gate("liquidity_space", plan["tp2_r"] > plan["tp1_r"],
             "NO_LIQUIDITY_SPACE_TO_TARGET", {"tp2_r": plan["tp2_r"]})
    else:
        gate("liquidity_space", False, "NO_LIQUIDITY_SPACE_TO_TARGET", None)

    weekly = evaluate_forex_weekly(history, at=at)
    gate("weekly_management", weekly["allowed"], ";".join(weekly["reasons"]) or None, weekly)
    gate("score", score >= minimum, f"FOREX_SCORE_BELOW_{minimum:g}", {"score": score})

    approved = all(g["passed"] for g in gates.values()) and direction is not None
    # Setup validity: one M15 execution candle from evaluation (see
    # core.signal_validity). Publication re-checks this deadline; an
    # expired setup becomes AGUARDAR, never a stale delivered signal.
    try:
        from core.signal_validity import forex_validity_seconds
        validity = forex_validity_seconds()
    except Exception:
        validity = 900.0
    evaluated = at or datetime.now(timezone.utc)
    if evaluated.tzinfo is None:
        evaluated = evaluated.replace(tzinfo=timezone.utc)
    valid_until = evaluated + timedelta(seconds=validity)
    result = {
        "evaluated_at_utc": evaluated.astimezone(timezone.utc).isoformat(),
        "valid_until_utc": valid_until.astimezone(timezone.utc).isoformat(),
        "valid_until_epoch": valid_until.timestamp(),
        "validity_seconds": validity,
        "approved": approved, "decision": "SETUP_FORTE" if approved else "AGUARDAR",
        "symbol": symbol, "direction": direction, "score": score,
        "score_minimum": minimum, "gates": gates, "reasons": reasons,
        "plan": plan if approved else None,
        "plan_preview": plan, "weekly": weekly, "session": session,
        "read_only": True, "execution_allowed": False,
    }
    result["user_message"] = format_forex_signal(result)
    return result


def format_forex_signal(result: Mapping[str, Any]) -> str:
    if not result.get("approved") or not result.get("plan"):
        reasons = "; ".join(result.get("reasons") or ["sem setup forte"])
        return (f"🏛️ FOREX SUPREME · AGUARDAR\n{result.get('symbol')} — "
                f"score {result.get('score'):.1f} (mínimo {result.get('score_minimum'):g})\n"
                f"Motivos: {reasons}")
    p = result["plan"]
    passed = ", ".join(k for k, g in result["gates"].items() if g["passed"])
    return "\n".join([
        "🏛️ FOREX SUPREME · SINAL (análise, sem execução)",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        f"💵 PAR: {result['symbol']} · {result['direction']}",
        f"🎯 Entrada referência: {p['entry_reference']}",
        f"🛑 Stop: {p['stop']} ({p['stop_pips']} pips, atrás da invalidação)",
        f"✅ TP1: {p['tp1']} ({p['tp1_pips']} pips · {p['tp1_r']}R) · "
        f"TP2: {p['tp2']} ({p['tp2_pips']} pips · {p['tp2_r']}R)",
        f"🛡️ Breakeven: {p['breakeven_rule']}",
        f"⚖️ Risco: {p['risk_pct']}% (US$ {p['risk_amount']}) · lote {p['lots']} · zero Gale",
        f"📊 Score: {result['score']:.1f} · filtros aprovados: {passed}",
    ])


def rank_forex(analyses: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Rank main pairs by score; best setup only when Supreme-approved."""
    rows = [a for a in analyses if str(a.get("symbol") or "").upper() in MAIN_PAIRS]
    ranked = sorted(rows, key=lambda a: _num(a.get("score")) or 0.0, reverse=True)
    best = next((a for a in ranked
                 if (a.get("forex_supreme") or {}).get("approved")), None)
    return {"ranking": [{"symbol": a.get("symbol"), "score": a.get("score"),
                         "direction": (a.get("forex_supreme") or {}).get("direction"),
                         "decision": (a.get("forex_supreme") or {}).get("decision")}
                        for a in ranked],
            "best_setup": best.get("symbol") if best else None,
            "read_only": True, "execution_allowed": False}
