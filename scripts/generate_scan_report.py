"""Generate a read-only Forex/Binary scan report from read-only gateway market_data.json.

This module must remain valid UTF-8 Python: it is compiled before any market
-data fetch, and compilation failure must prevent the scan from starting.
"""
from __future__ import annotations

import copy
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# GitHub invokes this file by path; make repository imports deterministic
# before either the canonical or dependency-free fallback config is imported.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The report must be runnable in the workflow's read-only lane even when an
# optional model dependency is unavailable. Keep the canonical config when it
# can be imported, but do not make report generation fail before it can emit a
# blocked, truthful report.
try:
    from config.settings import TRADING_CONFIG
except (ImportError, ModuleNotFoundError):
    # Keep the degraded-report path tied to the same dependency-free constant
    # used by the canonical TradingConfig, rather than duplicating a threshold.
    from config.score_thresholds import OFFICIAL_SCORE_MINIMUM

    class _FallbackTradingConfig:
        diamond_threshold = OFFICIAL_SCORE_MINIMUM
        supreme_threshold = 88.0
        noise_threshold = 75.0
        payout_minimum = 80
    TRADING_CONFIG = _FallbackTradingConfig()

from runtime_agent_registry import evidence_manifest
from market_data_contract import snapshot_id as make_snapshot_id
from scripts.signal_reporting import (add_signal_fields, build_signal_collections,
                                      enforce_delivery_validity)

M5_INTERVAL_SECONDS = 300
M5_MIN_COMPLETED_CANDLES = 25
# A closed M5 candle remains usable for directional bias for up to six minutes.
# Entry confirmation/actionability keeps the original five-minute age ceiling.
M5_BIAS_MAX_CLOSED_AGE_SECONDS = 360
M5_ENTRY_MAX_CLOSED_AGE_SECONDS = 300
# Confirmation validity at the planned entry second. The M5 candle must be
# fresh (<=300s) when checked at publication, but the entry is planned
# 150-210s ahead (lead clamp ceiling 240s + <60s formation alignment), so
# capping age-at-entry at 300s expired almost every valid signal by
# construction (2026-12-17: NZDUSD 80.5 unanimous CALL expired). A closed
# M5 trend confirmation remains valid through the following M5 bucket:
# 600s = publication freshness ceiling (300) + maximum planned lead (<300),
# so a signal that passes publication freshness can never expire before
# entry on this gate alone. Stale-at-publication still blocks above.
M5_CONFIRMATION_VALIDITY_AT_ENTRY_SECONDS = 600
M5_MAX_CLOSED_AGE_SECONDS = M5_ENTRY_MAX_CLOSED_AGE_SECONDS
M5_DATA_UNAVAILABLE_REASONS = {
    "M5_INVALID_CANDLES", "M5_INSUFFICIENT_COMPLETED_CANDLES",
    "M5_CLOSED_CANDLES_STALE", "M5_CANDLE_GAP",
}
FINAL_M1_MAX_AGE_SECONDS = 90

LIVE_BUFFER_SOURCE = "IQ_OPTION_DIRECT_LIVE_STREAM_BUFFER"
DIRECT_FINAL_SOURCE = "READONLY_GATEWAY_DIRECT_PER_SYMBOL_NO_CACHE"


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _final_timing_verified(payload: Any, max_closed_age_seconds: float) -> bool:
    """Accept direct uncached timing or a provably fresh live-stream buffer.

    Fail-closed: any missing/stale provenance field means not verified.
    Freshness limits are unchanged; only the provenance shape is recognized.
    """
    if not isinstance(payload, dict):
        return False
    if payload.get("read_only") is not True or payload.get("reason") is not None:
        return False
    if payload.get("status", "ok") != "ok":
        return False
    if payload.get("cache_used") is False:
        # Direct uncached lane (the only lane available to OTC symbols,
        # which have no warm live-stream buffer): the producer fetched
        # per-symbol with cache=false/fresh=true and stamped the closed
        # candle age at observation. Require that age within the same
        # freshness ceiling as every other lane; missing/stale age is
        # unverified. Actionability re-checks age at publication time.
        closed_age = _numeric(payload.get("closed_candle_age_seconds"))
        return closed_age is not None and 0.0 <= closed_age <= max_closed_age_seconds
    if payload.get("source") != LIVE_BUFFER_SOURCE or payload.get("cache_used") is not True:
        return False
    if payload.get("stream_fresh") is not True:
        return False
    stream_age = _numeric(payload.get("stream_update_age_seconds"))
    closed_age = _numeric(payload.get("closed_candle_age_seconds"))
    return (stream_age is not None and stream_age <= FINAL_M1_MAX_AGE_SECONDS
            and closed_age is not None and closed_age <= max_closed_age_seconds)


def _candles(payload: Any) -> list[dict[str, Any]]:
    """Accept the gateway's list or its usual {candles: [...]} envelope."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("candles", "data", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                found = _candles(value)
                if found:
                    return found
    return []


def _attach_advisory_evidence(analysis: dict[str, Any], symbol: str,
                              candles: list[dict[str, Any]],
                              observed_at: datetime) -> dict[str, Any]:
    """Attach legacy advisory evidence (candle filters + calendar).

    Measured evidence only, ported from Aline's old repositories: it never
    changes approval, vetoes, score, or actionability. Payout is unknown
    at this point (it lives in the gateway snapshot, enriched in main);
    the economic calendar has no event feed wired yet, so it reports
    ``calendar_unavailable`` explicitly.
    """
    try:
        from core.candle_filters import evaluate_candle_filters
        analysis["candle_filters"] = evaluate_candle_filters(candles)
    except Exception as exc:  # advisory evidence must never break the report
        analysis["candle_filters"] = {
            "status": "unavailable", "reason": type(exc).__name__,
            "advisory": True, "affects_approval": False,
            "read_only": True, "execution_allowed": False,
        }
    try:
        from core.economic_calendar import evaluate_calendar_risk
        analysis["economic_calendar"] = evaluate_calendar_risk(
            None, symbol, at=observed_at)
    except Exception as exc:
        analysis["economic_calendar"] = {
            "status": "calendar_unavailable", "reason": type(exc).__name__,
            "in_risk_window": None, "advisory": True,
            "affects_approval": False, "read_only": True,
            "execution_allowed": False,
        }
    return analysis


def _blocked_components(reason: str) -> dict[str, dict[str, str]]:
    names = ("timesfm", "xgboost", "finbert", "darts", "smc", "vsa",
             "liquidity", "probability_engine", "mem0_semantic",
             "news_api", "paper_performance", "cycle_catalog", "lse", "m5")
    return {name: {"status": "blocked", "reason": reason,
                   "role": "confirmation" if name == "m5" else "advisory_only" if name in {"finbert", "news_api", "liquidity", "probability_engine", "mem0_semantic", "paper_performance", "cycle_catalog", "lse"} else "fused",
                   "read_only": True} for name in names}


def _agent_dashboard(analyses: list[dict[str, Any]], lane: str) -> dict[str, Any]:
    """Project the dashboard from each analysis manifest, never separately."""
    rows = []
    names: set[str] = set()
    for analysis in analyses:
        manifest = analysis.get("evidence_manifest") or evidence_manifest(analysis.get("components"))
        agents = manifest.get("agents", {})
        executed = sorted(name for name, item in agents.items()
                          if item.get("state") in {"executed_and_fused", "executed_advisory_only"})
        blocked = sorted(name for name, item in agents.items()
                         if item.get("state") == "declared_or_blocked")
        names.update(agents)
        rows.append({
            "symbol": analysis.get("symbol"),
            "market": analysis.get("market"),
            "score": analysis.get("score"),
            "approved": bool(analysis.get("approved", False)),
            "signal_actionable": bool(analysis.get("signal_actionable", False)),
            "actionability_reasons": analysis.get("actionability_reasons", []),
            "vetoes": analysis.get("vetoes", []),
            "specialists_executed": executed,
            "specialists_blocked": blocked,
            "committee_consensus": (analysis.get("specialist_committee") or {}).get("consensus"),
            "committee_missing_required": (analysis.get("specialist_committee") or {}).get("missing_required", []),
            "read_only": True,
            "execution_allowed": False,
        })
    return {"lane": lane, "mode": "read_only", "execution_allowed": False,
            "analyses": rows, "specialist_names": sorted(names)}


def _auxiliary(symbol: str) -> dict[str, Any]:
    """Load model evidence without allowing it to veto the chart decision."""
    out = {}
    for filename, key in (("reports/darts_inference.json", "darts"), ("reports/finbert_inference.json", "finbert")):
        path = Path(filename)
        try:
            payload = json.loads(path.read_text())
            item = (payload.get("components") or {}).get(symbol)
            if item:
                item = dict(item)
                item.update(role="auxiliary_only", veto_authority="chart_only")
                out[key] = item
        except (OSError, json.JSONDecodeError):
            out[key] = {"status": "error", "reason": "EVIDENCE_ARTIFACT_UNAVAILABLE", "role": "auxiliary_only", "veto_authority": "chart_only"}
    return out


def _iso(ts: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _direction(market: str, result: dict[str, Any], candles: list[dict[str, Any]]) -> tuple[str, str]:
    """Return a direction only when an analysis engine explicitly provides it."""
    raw = result.get('direction') or result.get('signal') or result.get('side') or result.get('bias')
    text = str(raw or '').upper()
    if any(x in text for x in ('CALL', 'BUY', 'UP', 'COMPRA', 'LONG')):
        return ('CALL' if market in ('binary', 'otc') else 'BUY'), 'engine'
    if any(x in text for x in ('PUT', 'SELL', 'DOWN', 'VENDA', 'SHORT')):
        return ('PUT' if market in ('binary', 'otc') else 'SELL'), 'engine'
    return 'NEUTRAL', 'no_explicit_engine_direction'


def _timing_fields(candles: list[dict[str, Any]], observed_at: datetime,
                   final_completed_timestamp: Any = None) -> dict[str, Any]:
    timestamps = [x.get('timestamp') for x in candles if x.get('timestamp') is not None]
    # Final timing is supplied by a fresh direct per-symbol fetch. It is never
    # inferred from the possibly older analysis snapshot.
    last = final_completed_timestamp if final_completed_timestamp is not None else (timestamps[-1] if timestamps else None)
    first = timestamps[0] if timestamps else None
    age = None
    if last is not None:
        try:
            # Gateway timestamps mark the M1 candle start. Age is measured
            # from its close so reports do not overstate staleness by 60 sec.
            age = max(0.0, observed_at.timestamp() - (float(last) + 60.0))
        except (TypeError, ValueError): pass
    return {'candle_count': len(candles), 'first_candle_timestamp_utc': _iso(first),
            'last_candle_timestamp_utc': _iso(last), 'observed_at_utc': observed_at.isoformat(),
            'candle_age_seconds': round(age, 3) if age is not None else None}


def _native_m5_bias(closed_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Report M5 trend independently of a candidate direction; never approves a trade."""
    import pandas as pd

    close = pd.to_numeric(pd.Series([row.get("close") for row in closed_rows]), errors="coerce").dropna()
    if len(close) < 25:
        return {"m5_bias": None, "m5_bias_reason": "M5_INSUFFICIENT_CLOSES"}
    fast = close.ewm(span=9, adjust=False).mean()
    slow = close.ewm(span=21, adjust=False).mean()
    last_fast, last_slow, last_close = float(fast.iloc[-1]), float(slow.iloc[-1]), float(close.iloc[-1])
    slope = float(fast.iloc[-1] - fast.iloc[-4])
    if last_fast > last_slow and last_close > last_slow and slope > 0:
        bias = "CALL"
    elif last_fast < last_slow and last_close < last_slow and slope < 0:
        bias = "PUT"
    else:
        bias = "NEUTRAL"
    bias_reason = "M5_BIAS_EMA9_EMA21_SLOPE" if bias in {"CALL", "PUT"} else "M5_BIAS_NEUTRAL"
    return {
        "m5_bias": bias,
        "m5_vote": bias if bias in {"CALL", "PUT"} else None,
        "m5_bias_reason": bias_reason,
        "vote_reason": bias_reason,
        "m5_bias_method": "closed_M5_EMA9_vs_EMA21_and_EMA9_slope_3_candles",
        "m5_ema9": last_fast,
        "m5_ema21": last_slow,
        "m5_ema9_slope_3_candles": slope,
        "m5_last_close": last_close,
    }


def _m5_confirmation_evidence(candles: list[dict[str, Any]], direction: str,
                              observed_at: datetime, bundle_snapshot_id: str,
                              source: str = "market_data.json:m5_candles") -> dict[str, Any]:
    """Report native M5 bias and confirm only against an independent candidate direction."""
    observed_ts = observed_at.timestamp()
    completed: list[tuple[float, dict[str, Any]]] = []
    invalid_count = 0
    for row in candles:
        if not isinstance(row, dict):
            invalid_count += 1
            continue
        try:
            ts = float(row.get("timestamp"))
            prices = [float(row.get(key)) for key in ("open", "high", "low", "close")]
        except (TypeError, ValueError):
            invalid_count += 1
            continue
        if not math.isfinite(ts) or not all(math.isfinite(value) for value in prices):
            invalid_count += 1
            continue
        op, high, low, close = prices
        if high < max(op, close) or low > min(op, close) or high < low:
            invalid_count += 1
            continue
        if ts + M5_INTERVAL_SECONDS <= observed_ts:
            completed.append((ts, row))
    completed.sort(key=lambda pair: pair[0])
    closed_rows = [row for _, row in completed]
    latest_close_ts = completed[-1][0] + M5_INTERVAL_SECONDS if completed else None
    closed_age = max(0.0, observed_ts - latest_close_ts) if latest_close_ts is not None else None

    base = {
        "timeframe": "M5",
        "status": "blocked",
        "confirmed": False,
        "m5_confirmed": False,
        "m5_bias": None,
        "m5_vote": None,
        "m5_bias_status": "blocked",
        "m5_confirmation_status": "blocked",
        "m5_confirmation_reason": None,
        "reason": None,
        "received_candles": len(candles),
        "valid_closed_candles": len(closed_rows),
        "invalid_candles": invalid_count,
        "latest_completed_candle_close_utc": _iso(latest_close_ts),
        "closed_candle_age_seconds": round(closed_age, 3) if closed_age is not None else None,
        "snapshot_id": bundle_snapshot_id,
        "source": source,
        "read_only": True,
        "execution_allowed": False,
    }
    if invalid_count:
        base["reason"] = "M5_INVALID_CANDLES"
        return base
    if len(closed_rows) < M5_MIN_COMPLETED_CANDLES:
        base["reason"] = "M5_INSUFFICIENT_COMPLETED_CANDLES"
        return base
    if closed_age is None or closed_age > M5_BIAS_MAX_CLOSED_AGE_SECONDS:
        base["reason"] = "M5_CLOSED_CANDLES_STALE"
        return base
    recent = completed[-M5_MIN_COMPLETED_CANDLES:]
    if any(abs((b[0] - a[0]) - M5_INTERVAL_SECONDS) > 2 for a, b in zip(recent, recent[1:])):
        base["reason"] = "M5_CANDLE_GAP"
        return base

    # A valid closed-candle bias is an independent vote before any M1
    # candidate exists. Final confirmation remains a separate later gate.
    try:
        bias_evidence = _native_m5_bias(closed_rows)
    except Exception as exc:
        base["reason"] = f"M5_BIAS_CALCULATION_ERROR:{type(exc).__name__}"
        return base
    base.update(bias_evidence)
    if base.get("m5_bias") not in {"CALL", "PUT", "NEUTRAL"}:
        base["reason"] = "M5_BIAS_CALCULATION_ERROR"
        return base
    base["status"] = "inference_ok"
    base["m5_bias_status"] = "inference_ok"
    base["candidate_direction"] = direction if direction in {"CALL", "PUT"} else None
    if direction not in {"CALL", "PUT"}:
        base["reason"] = ("M5_CONFIRMATION_AWAITING_DIRECTION"
                           if base.get("m5_vote") else "M5_BIAS_NEUTRAL")
        base["m5_confirmation_status"] = "awaiting_direction"
        base["m5_confirmation_reason"] = base["reason"]
        base["confirmation_state"] = "no_candidate_direction"
        return base

    if closed_age > M5_ENTRY_MAX_CLOSED_AGE_SECONDS:
        base["m5_confirmation_status"] = "blocked"
        base["m5_confirmation_reason"] = "M5_CONFIRMATION_STALE_FOR_ENTRY"
        base["reason"] = "M5_CONFIRMATION_STALE_FOR_ENTRY"
        base["confirmation_state"] = "stale_for_entry"
        return base

    try:
        from engines.binary.operational import BinaryPolicy
        confirmed = BinaryPolicy.m5_confirmation(closed_rows, direction)
    except Exception as exc:
        base["status"] = "blocked"
        base["m5_confirmation_status"] = "error"
        base["m5_confirmation_reason"] = f"M5_CONFIRMATION_CALCULATION_ERROR:{type(exc).__name__}"
        base["reason"] = base["m5_confirmation_reason"]
        base["confirmation_state"] = "calculation_error"
        return base
    entry_reason = None if confirmed else "M5_DIRECTION_NOT_CONFIRMED"
    base.update({
        "status": "inference_ok",
        "m5_confirmation_status": "confirmed" if confirmed else "not_confirmed",
        "m5_confirmation_reason": entry_reason,
        "confirmed": bool(confirmed),
        "m5_confirmed": bool(confirmed),
        "reason": entry_reason,
        "confirmation_state": "confirmed" if confirmed else "m5_bias_did_not_confirm_candidate",
        "valid_closed_candles": len(closed_rows),
    })
    return base


def _shadow_policy(market: str, score: float | None, direction: str | None, candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Shadow lane only; never changes official approval or execution."""
    if market != "otc":
        return {}
    value = float(score or 0)
    eligible = bool(candles) and 90.0 <= value < 95.0 and direction in ("CALL", "PUT")
    return {"lane": "shadow", "shadow_eligibility_minimum_score": 90.0,
            "shadow_eligibility_maximum_score_exclusive": 95.0,
            "official_minimum_score": float(TRADING_CONFIG.diamond_threshold),
            "eligible": eligible, "requires_live_timing": True,
            "execution_allowed": False,
            "reason": "SCORE_90_94_REQUIRES_LIVE_TIMING" if eligible else "OUTSIDE_SHADOW_BAND_OR_MISSING_DIRECTION"}


_SCORE_ONLY_VETO_MARKERS = (
    "SCORE_BELOW", "RUÍDO_MARKET_LIQUIDITY_LOW", "SCORE_MINIMUM",
    "SHARED_AI_VETO",
)

def _score_only(veto: Any) -> bool:
    text = str(veto or "").upper()
    return any(marker in text for marker in _SCORE_ONLY_VETO_MARKERS)

def _mode_contract(analysis: dict[str, Any]) -> dict[str, Any]:
    """Expose both gates without allowing NO_SCORE_MODE to bypass anything else."""
    score = analysis.get("score")
    score_value = float(score) if isinstance(score, (int, float)) else None
    vetoes = [str(v) for v in (analysis.get("vetoes") or [])]
    non_score = [v for v in vetoes if not _score_only(v)]
    threshold = float(TRADING_CONFIG.diamond_threshold)
    score_passed = score_value is not None and score_value >= threshold
    direction = analysis.get("direction_calculated") or analysis.get("direction") or "NEUTRAL"
    votes = analysis.get("direction_votes")
    if votes is None:
        votes = 1 if str(direction).upper() in {"CALL", "PUT", "BUY", "SELL"} else 0
    timing = analysis.get("candle_timing") or {}
    common = {"direction": direction, "direction_votes": votes, "timing": timing,
              "score_before_bonus": analysis.get("score_before_bonus", score_value),
              "consensus_bonus": analysis.get("consensus_bonus", 0),
              "consensus_bonus_reason": analysis.get("consensus_bonus_reason", "NO_CONFIRMED_DIRECTION"),
              "other_gates": {"passed": not non_score, "vetoes": non_score}}
    return {
        "score_mode": {**common, "mode": "SCORE_MODE", "score": score_value,
                       "threshold": threshold, "score_gate": {"required": True, "passed": score_passed,
                       "vetoes": [] if score_passed else ["SCORE_BELOW_MINIMUM"]},
                       "approved": bool(score_passed and not non_score),
                       "vetoes": non_score + ([] if score_passed else ["SCORE_BELOW_MINIMUM"])},
        "no_score_mode": {**common, "mode": "NO_SCORE_MODE", "score": score_value,
                          "threshold": threshold, "score_gate": {"required": False, "passed": True,
                          "bypassed": True, "ignored_vetoes": ["SCORE_BELOW_MINIMUM"]},
                          "approved": bool(not non_score), "vetoes": non_score},
    }

def _score_report_fields(core_analysis: dict[str, Any]) -> dict[str, Any]:
    """Project score provenance without replacing absent evidence with guesses."""
    breakdown = core_analysis.get("score_breakdown")
    breakdown = breakdown if isinstance(breakdown, dict) else {}
    return {
        "technical_score": core_analysis.get("technical_score"),
        "technical_score_source": breakdown.get("technical_score_source"),
        "score_components": breakdown.get("score_components", core_analysis.get("score_components", {})),
        "score_fusion": breakdown.get("score_fusion", core_analysis.get("score_fusion", {})),
        "score_breakdown": breakdown,
        "score_source": breakdown.get("score_source"),
        "score_before_bonus": core_analysis.get("score_before_bonus"),
        "consensus_bonus": core_analysis.get("consensus_bonus", 0),
        "consensus_bonus_reason": core_analysis.get("consensus_bonus_reason", "NO_CONFIRMED_DIRECTION"),
        "technical_core_direction_source": core_analysis.get("technical_core_direction_source", "neutral"),
        "technical_core_momentum": core_analysis.get("technical_core_momentum"),
        "technical_core_aligned": core_analysis.get("technical_core_aligned"),
        "technical_core_reason": core_analysis.get("technical_core_reason"),
    }


def _candle_direction_observed(market: str, candles: list[dict[str, Any]]) -> str | None:
    """Describe the last candle-to-candle movement without treating it as a vote."""
    closes = []
    for row in candles:
        if not isinstance(row, dict):
            continue
        try:
            close = float(row.get("close"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(close):
            closes.append(close)
    if len(closes) < 2:
        return None
    change = closes[-1] - closes[-2]
    if change == 0:
        return None
    if market in {"binary", "otc"}:
        return "CALL" if change > 0 else "PUT"
    return "BUY" if change > 0 else "SELL"


def _analysis_timing(market: str, result: dict[str, Any], candles: list[dict[str, Any]], observed_at: datetime,
                     final_timing: dict[str, Any] | None = None) -> dict[str, Any]:
    valid_directions = {"CALL", "PUT", "BUY", "SELL"}
    candle_observation = _candle_direction_observed(market, candles)
    aggregated = isinstance(result.get("direction_votes"), dict)
    if aggregated:
        confirmed_direction = str(result.get("direction_confirmed") or "NEUTRAL").upper()
        observed = result.get("direction_observed")
        if observed is None:
            observed_direction = candle_observation
            observed_source = "candle_close_movement" if candle_observation else None
        else:
            observed_direction = str(observed).upper()
            observed_source = result.get("direction_observed_source") or "independent_direction_votes"
        source = str(result.get("direction_source") or "independent_direction_votes")
    else:
        engine_direction, source = _direction(market, result, candles)
        observed_direction = candle_observation
        observed_source = "candle_close_movement" if candle_observation else None
        confirmed_direction = (engine_direction if source == "engine" and engine_direction in valid_directions
                               else None)
    final_payload = final_timing if isinstance(final_timing, dict) else {}
    final_ts = final_payload.get("final_completed_timestamp")
    final_verified = (final_ts is not None
                      and _final_timing_verified(final_payload, FINAL_M1_MAX_AGE_SECONDS))
    timing = _timing_fields(candles, observed_at, final_ts if final_verified else None)
    if final_verified:
        # Canonical lane label, not the gateway's own source string: the
        # direct OTC lane reports a provider source (e.g. historical
        # candles) that never matched the actionability whitelist, so
        # every OTC pair was FINAL_M1_TIMING_UNVERIFIED even when fresh
        # (2026-12-17 proof: AUDUSD-OTC/GBPUSD-OTC unanimous, blocked).
        # The provider string is preserved separately for audit.
        timing["source"] = (LIVE_BUFFER_SOURCE
                            if final_payload.get("cache_used") is True
                            else DIRECT_FINAL_SOURCE)
        timing["provider_source"] = final_payload.get("source")
        timing["cache_used"] = final_payload.get("cache_used") is True
        timing["stream_fresh"] = final_payload.get("stream_fresh") is True
        timing["stream_update_age_seconds"] = final_payload.get("stream_update_age_seconds")
        timing["closed_candle_age_seconds"] = final_payload.get("closed_candle_age_seconds")
        timing["read_only"] = True
    else:
        timing["source"] = "analysis_snapshot"
        timing["cache_used"] = None
    last_ts = (final_ts if final_verified else
               (candles[-1].get('timestamp') if candles else None))
    expiry_seconds = 60
    expiry_ts = None
    try: expiry_ts = float(last_ts) + expiry_seconds if last_ts is not None else None
    except (TypeError, ValueError): pass
    result_fields = {'direction_observed': observed_direction,
                     'direction_observed_source': observed_source,
                     'direction_confirmed': confirmed_direction,
                     'direction_source': source,
                     'direction_votes': result.get("direction_votes"),
                     'direction_vote_reasons': result.get("direction_vote_reasons"),
                     'direction_vote_counts': result.get("direction_vote_counts"),
                     'direction_valid_votes': result.get("direction_valid_votes"),
                     'direction_required_votes': result.get("direction_required_votes"),
                     'direction_source_status': result.get("direction_source_status"),
                     'direction_reason': result.get("direction_reason"),
                     'candle_timing': timing,
                     'expiration': {'duration_seconds': expiry_seconds, 'expected_timestamp_utc': _iso(expiry_ts),
                                    'status': 'pending_expiration', 'hypothetical_result': None,
                                    'result_reason': 'Future candle required; no outcome fabricated.'}}
    if confirmed_direction in valid_directions:
        result_fields['direction_calculated'] = confirmed_direction
    return result_fields


def _timestamp_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _finalize_signal_actionability(analysis: dict[str, Any], checked_at: datetime,
                                   sniper_mode: bool = False) -> dict[str, Any]:
    """Separate engine approval from a currently timed, usable signal candidate."""
    market = str(analysis.get("market") or "").lower()
    direction = str(analysis.get("direction_confirmed") or "").upper()
    valid_directions = {"CALL", "PUT"} if market in {"binary", "otc"} else {"BUY", "SELL"}
    reasons: list[str] = []

    if direction in valid_directions:
        try:
            # Keep report importable in constrained/offline environments; missing
            # timing infrastructure fails closed for actionability, never open.
            from engines.binary.sniper_timing import plan_official_entry, plan_sniper_window
            if market in {"binary", "otc"}:
                candle_timing_evidence = analysis.get("candle_timing") or {}
                m5_evidence = analysis.get("m5_confirmation") or {}
                timing = plan_official_entry(
                    epoch=checked_at.timestamp(), direction=direction,
                    score=analysis.get("score"),
                    momentum_aligned=(True if m5_evidence.get("confirmed") is True else None),
                    stream_age_seconds=candle_timing_evidence.get("stream_update_age_seconds"),
                )
            else:
                from core.signal_validity import min_lead_seconds as _min_lead
                timing = plan_sniper_window(
                    epoch=checked_at.timestamp(), timeframe="M1",
                    minimum_lead=int(_min_lead()),
                    expiration_timeframe="M3" if sniper_mode else None,
                )
        except (ImportError, ModuleNotFoundError):
            timing = {"valid": False, "reason": "SNIPER_TIMING_PLANNER_UNAVAILABLE",
                      "execution_allowed": False}
    else:
        timing = {
            "valid": False, "reason": "DIRECTION_UNCONFIRMED",
            "execution_allowed": False,
        }
    analysis["entry_timing"] = {
        **timing,
        "entry_at_utc": _iso(timing.get("entry_timestamp")),
        "expiry_at_utc": _iso(timing.get("expiry_timestamp")),
        "checked_at_utc": checked_at.isoformat(),
        "read_only": True,
        "execution_allowed": False,
    }
    if market in {"binary", "otc"} and timing.get("expiration_timeframe") == "M3":
        analysis["expiration"] = {
            "duration_seconds": timing.get("expiration_duration_seconds"),
            "entry_timeframe": "M1",
            "timeframe": "M3",
            "entry_timestamp_utc": _iso(timing.get("entry_timestamp")),
            "expected_timestamp_utc": _iso(timing.get("expiry_timestamp")),
            "status": "pending_expiration" if timing.get("valid") is True else "pending_entry_timing",
            "hypothetical_result": None,
            "read_only": True,
            "execution_allowed": False,
        }

    if analysis.get("approved") is not True:
        reasons.append("OFFICIAL_ANALYSIS_NOT_APPROVED")
    if direction not in valid_directions:
        reasons.append("DIRECTION_UNCONFIRMED")
    if timing.get("valid") is not True:
        reasons.append(str(timing.get("reason") or "SNIPER_TIMING_INVALID"))

    candle_timing = analysis.get("candle_timing") or {}
    last_m1 = _timestamp_epoch(candle_timing.get("last_candle_timestamp_utc"))
    provenance_payload = {
        "source": candle_timing.get("source"),
        "read_only": True,
        "cache_used": candle_timing.get("cache_used"),
        "status": "ok",
        "reason": None,
        "stream_fresh": candle_timing.get("stream_fresh"),
        "stream_update_age_seconds": candle_timing.get("stream_update_age_seconds"),
        "closed_candle_age_seconds": candle_timing.get("closed_candle_age_seconds"),
    }
    if (last_m1 is None
            or candle_timing.get("source") not in {DIRECT_FINAL_SOURCE, LIVE_BUFFER_SOURCE}
            or not _final_timing_verified(provenance_payload, FINAL_M1_MAX_AGE_SECONDS)):
        reasons.append("FINAL_M1_TIMING_UNVERIFIED")
    else:
        m1_age = max(0.0, checked_at.timestamp() - (last_m1 + 60.0))
        candle_timing["age_at_actionability_check_seconds"] = round(m1_age, 3)
        if m1_age > FINAL_M1_MAX_AGE_SECONDS:
            reasons.append("FINAL_M1_CANDLE_STALE")

    if market in {"binary", "otc"}:
        m5 = analysis.get("m5_confirmation") or {}
        if m5.get("confirmed") is not True:
            reasons.append(str(m5.get("reason") or "M5_NOT_CONFIRMED"))
        latest_m5_close = _timestamp_epoch(m5.get("latest_completed_candle_close_utc"))
        if latest_m5_close is None:
            reasons.append("M5_CLOSE_TIMESTAMP_UNVERIFIED")
        else:
            m5_age = max(0.0, checked_at.timestamp() - latest_m5_close)
            m5["age_at_actionability_check_seconds"] = round(m5_age, 3)
            m5["closed_candle_age_at_publication_seconds"] = round(m5_age, 3)
            if m5_age > M5_ENTRY_MAX_CLOSED_AGE_SECONDS:
                reasons.append("M5_CLOSED_CANDLES_STALE_AT_PUBLICATION")
            lead = float(timing.get("lead_time_seconds") or 0.0)
            m5["confirmation_age_at_entry_seconds"] = round(m5_age + lead, 3)
            if timing.get("valid") is True and m5_age + lead > M5_CONFIRMATION_VALIDITY_AT_ENTRY_SECONDS:
                reasons.append("M5_CONFIRMATION_EXPIRES_BEFORE_ENTRY")

    inconsistency = analysis.get("inconsistency_veto")
    if (market in {"binary", "otc"} and isinstance(inconsistency, dict)
            and inconsistency.get("vetoed") is True
            and inconsistency.get("would_have_been_approved") is True):
        # The veto already removed approval in _analyse; repeat it here so
        # no finalize path can resurrect the official signal, surface the
        # stable code in the summary reasons, and complete the shadow
        # record with the planned timing for later outcome measurement.
        analysis["approved"] = False
        code = str(inconsistency.get("code")
                   or "INCONSISTENCY_OPPOSING_MARUBOZU_MOMENTUM")
        reasons.append(code)
        shadow = inconsistency.get("shadow")
        if isinstance(shadow, dict):
            entry_timing = analysis.get("entry_timing") or {}
            expiration = analysis.get("expiration") or {}
            shadow["planned_entry_timestamp_utc"] = (
                entry_timing.get("entry_at_utc")
                or expiration.get("entry_timestamp_utc"))
            shadow["planned_expiry_timestamp_utc"] = (
                entry_timing.get("expiry_at_utc")
                or expiration.get("expected_timestamp_utc"))
            shadow["planned_entry_timing"] = entry_timing or None
            other_reasons = [reason for reason in reasons
                             if reason not in {"OFFICIAL_ANALYSIS_NOT_APPROVED", code}]
            shadow["would_have_been_actionable"] = not other_reasons
            shadow["outcome_status"] = (
                "pending_expiration" if timing.get("valid") is True
                else "pending_entry_timing")
            shadow["hypothetical_result"] = None

    analysis["actionability_checked_at_utc"] = checked_at.isoformat()
    analysis["actionability_reasons"] = list(dict.fromkeys(reasons))
    analysis["signal_actionable"] = not analysis["actionability_reasons"]
    analysis["read_only"] = True
    analysis["execution_allowed"] = False
    analysis["executor_enabled"] = False
    return analysis


def _fetch_fresh_m1_timing(symbol: str) -> dict[str, Any] | None:
    """One uncached direct M1 fetch for a single candidate symbol.

    Same lane/contract as scripts/refresh_final_timing.py (cache=false,
    fresh=true, market_type by suffix). Returns None on any failure so the
    caller stays fail-closed.
    """
    import urllib.parse
    import urllib.request

    base = os.getenv("MARKET_GATEWAY_URL",
                     "https://iqoption-readonly-gateway.onrender.com").rstrip("/")
    query = urllib.parse.urlencode({
        "symbol": symbol, "interval": 60, "count": 120,
        "market_type": "OTC" if symbol.upper().endswith("-OTC") else "REAL",
        "cache": "false", "fresh": "true"})
    try:
        with urllib.request.urlopen(base + "/api/market/candles?" + query,
                                    timeout=15) as response:
            payload = json.load(response)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("cache_used") is True or payload.get("fresh") is False \
            or payload.get("stale") is True:
        return None
    observed = time.time()
    closed = []
    for row in payload.get("candles") or []:
        if not isinstance(row, dict):
            continue
        ts = _numeric(row.get("timestamp"))
        if ts is not None and ts + 60 <= observed:
            closed.append(ts)
    if not closed:
        return None
    final_ts = max(closed)
    return {"final_completed_timestamp": final_ts,
            "observed_timestamp": observed,
            "closed_candle_age_seconds": round(max(0.0, observed - (final_ts + 60)), 3),
            "provider_source": payload.get("source")}


def _refresh_stale_candidates(analyses: list[dict[str, Any]],
                              fetch=None, now_fn=None) -> list[dict[str, Any]]:
    """Re-fetch final M1 only for approved candidates blocked as stale.

    Root cause (2026-12-19 OTC): final timing is fetched serially for all
    10 symbols before analysis, and actionability re-measures candle age
    after every pair is analysed, so a candidate that was fresh when
    fetched crosses the 90s ceiling purely from queue+analysis time
    (e.g. USDCAD-OTC 89.3 approved, FINAL_M1_CANDLE_STALE). Refreshing
    just the approved stale candidates at the end restores a truthful
    freshness check without loosening the 90s ceiling: a truly stale or
    failed refresh leaves the candidate blocked (fail-closed).
    """
    fetch = fetch or _fetch_fresh_m1_timing
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    for analysis in analyses:
        if str(analysis.get("market") or "").lower() not in {"binary", "otc"}:
            continue
        if analysis.get("approved") is not True \
                or analysis.get("signal_actionable") is True:
            continue
        if "FINAL_M1_CANDLE_STALE" not in (analysis.get("actionability_reasons") or []):
            continue
        symbol = str(analysis.get("symbol") or "")
        if not symbol:
            continue
        fresh = fetch(symbol)
        candle_timing = analysis.setdefault("candle_timing", {})
        if not fresh or _numeric(fresh.get("closed_candle_age_seconds")) is None \
                or float(fresh["closed_candle_age_seconds"]) > FINAL_M1_MAX_AGE_SECONDS:
            candle_timing["candidate_refresh"] = {
                "attempted": True, "refreshed": False,
                "reason": "REFRESH_STILL_STALE_OR_FAILED"}
            continue
        candle_timing.update({
            "source": DIRECT_FINAL_SOURCE,
            "provider_source": fresh.get("provider_source"),
            "cache_used": False,
            "stream_fresh": False,
            "stream_update_age_seconds": None,
            "closed_candle_age_seconds": fresh["closed_candle_age_seconds"],
            "last_candle_timestamp_utc": _iso(fresh["final_completed_timestamp"]),
            "observed_at_utc": _iso(fresh["observed_timestamp"]),
            "read_only": True,
            "candidate_refresh": {"attempted": True, "refreshed": True,
                                  "reason": "FINAL_M1_REFRESHED_AT_PUBLICATION"},
        })
        _finalize_signal_actionability(analysis, now_fn())
    return analyses


def _apply_direction_veto(analysis: dict[str, Any]) -> dict[str, Any]:
    """Fail closed if an approved result has no explicit engine direction."""
    result = dict(analysis)
    if not result.get('approved'):
        return result
    confirmed = str(result.get('direction_confirmed') or '').upper()
    if confirmed in {'CALL', 'PUT', 'BUY', 'SELL'}:
        return result
    raw_vetoes = result.get('vetoes')
    vetoes = list(raw_vetoes) if isinstance(raw_vetoes, (list, tuple, set)) else []
    if 'DIRECTION_UNCONFIRMED' not in vetoes:
        vetoes.append('DIRECTION_UNCONFIRMED')
    result['approved'] = False
    result['vetoes'] = vetoes
    result['direction_reason'] = 'DIRECTION_UNCONFIRMED'
    return result


def _apply_inconsistency_veto(analysis: dict[str, Any],
                              candles: list[dict[str, Any]],
                              observed_at: datetime) -> dict[str, Any]:
    """Block an official binary/OTC signal on positive inconsistency only.

    Authorized 2026-12-18 (AUDUSD PUT loss): a relevant marubozu opposite
    to the direction on the last closed M1 candle TOGETHER WITH short
    momentum (3 and 5 closed candles) against the direction vetoes an
    otherwise approved signal. Missing/insufficient evidence never blocks.
    The blocked signal is recorded in shadow (outcome pending, never
    fabricated) so emitted-vs-blocked assertividade can be measured.
    Forex is untouched: this only runs on the binary/OTC lane.
    """
    market = str(analysis.get("market") or "").lower()
    if market not in {"binary", "otc"}:
        return analysis
    direction = str(analysis.get("direction_calculated")
                    or analysis.get("direction_confirmed") or "").upper()
    would_have_been_approved = analysis.get("approved") is True
    try:
        from core.inconsistency_veto import evaluate_inconsistency_veto
        from market_data_contract import closed_candles
        closed = closed_candles(candles, 60, now=observed_at.timestamp())
        evidence = evaluate_inconsistency_veto(closed, direction)
    except Exception as exc:  # evidence unavailable must never block
        evidence = {
            "vetoed": False, "code": None, "status": "unavailable",
            "reason": type(exc).__name__, "direction": direction or None,
            "marubozu": None, "momentum_3": None, "momentum_5": None,
            "candles_used": 0, "read_only": True, "execution_allowed": False,
        }
    shadow = None
    if evidence.get("vetoed") is True:
        shadow = {
            "lane": "shadow",
            "code": evidence.get("code"),
            "would_have_been_approved": would_have_been_approved,
            "would_have_been_actionable": None,
            "direction": direction,
            "score": analysis.get("score"),
            "marubozu": evidence.get("marubozu"),
            "momentum_3": evidence.get("momentum_3"),
            "momentum_5": evidence.get("momentum_5"),
            "planned_entry_timestamp_utc": None,
            "planned_expiry_timestamp_utc": None,
            "planned_entry_timing": None,
            "outcome_status": "pending_entry_timing",
            "hypothetical_result": None,
            "read_only": True,
            "execution_allowed": False,
        }
    analysis["inconsistency_veto"] = {
        **evidence,
        "would_have_been_approved": would_have_been_approved,
        "shadow": shadow,
    }
    if evidence.get("vetoed") is True and would_have_been_approved:
        code = str(evidence.get("code")
                   or "INCONSISTENCY_OPPOSING_MARUBOZU_MOMENTUM")
        vetoes = [str(v) for v in (analysis.get("vetoes") or [])]
        if code not in vetoes:
            vetoes.append(code)
        analysis["vetoes"] = vetoes
        analysis["explanation"] = "; ".join(vetoes)
        analysis["approved"] = False
        analysis["signal_actionable"] = False
    return analysis


_CALENDAR_EVENTS: Any = ...


def _calendar_events() -> Any:
    """Scheduled events for the Forex news gate, fetched once per report.

    Uses core.calendar_feed (1h cache). Returns the event list, or None
    when the feed is unavailable/disabled so the gate stays fail-closed.
    """
    global _CALENDAR_EVENTS
    if _CALENDAR_EVENTS is not ...:
        return _CALENDAR_EVENTS
    import os as _os
    if _os.getenv("FOREX_CALENDAR_FEED", "on").lower() == "off":
        _CALENDAR_EVENTS = None
        return None
    try:
        from core.calendar_feed import fetch_calendar_events
        result = fetch_calendar_events()
        _CALENDAR_EVENTS = result["events"] if result["status"] == "ok" else None
    except Exception:
        _CALENDAR_EVENTS = None
    return _CALENDAR_EVENTS


def _analyse(market: str, symbol: str, candles: list[dict[str, Any]], observed_at: datetime,
             final_timing: dict[str, Any] | None = None,
             m5_candles: list[dict[str, Any]] | None = None,
             market_snapshot_id: str | None = None) -> dict[str, Any]:
    final_payload = final_timing if isinstance(final_timing, dict) else {}
    final_m1_timing = final_payload.get("m1") if isinstance(final_payload.get("m1"), dict) else final_payload
    timing = _analysis_timing(market, {}, candles, observed_at, final_m1_timing)

    # Empty/invalid gateway payloads are a valid fail-closed outcome.  Handle
    # them before importing model/engine modules: those imports are optional
    # and previously raised (for example missing pytz/numpy), causing the
    # workflow to publish REPORT_GENERATOR_FAILED instead of a real report.
    if not candles:
        components = _blocked_components("NO_FRESH_GATEWAY_CANDLES")
        if market == "otc":
            components.update(_auxiliary(symbol))
        blocked_result = {"market": market, "symbol": symbol, "status": "blocked",
                "reason": "NO_FRESH_GATEWAY_CANDLES", "decision_basis": "OTC_IQ_CHART_AUTHORITATIVE" if market == "otc" else "MISSING_INVALID_CANDLES",
                "chart_evidence": {"ema_cascade": "engine", "algorithmic_cycle": "blocked",
                                   "wick_rejection": "blocked", "previous_candle": "blocked",
                                   "vsa": "blocked", "m5_confirmation": "blocked"} if market == "otc" else {},
                "components": components, "read_only": True,
                "execution_allowed": False, "executor_enabled": False,
                "shadow_policy": _shadow_policy(market, None, None, candles), **timing,
                "score_mode": _mode_contract({"vetoes": ["NO_FRESH_GATEWAY_CANDLES"]})["score_mode"],
                "no_score_mode": _mode_contract({"vetoes": ["NO_FRESH_GATEWAY_CANDLES"]})["no_score_mode"]}
        if market in {"binary", "otc"}:
            blocked_result["m5_confirmation"] = {
                "timeframe": "M5", "status": "blocked", "confirmed": False,
                "reason": "M1_DATA_MISSING", "received_candles": len(m5_candles or []),
                "execution_allowed": False, "read_only": True,
            }
        return _attach_advisory_evidence(blocked_result, symbol, candles, observed_at)

    # Heavy engines are imported only for a payload that actually contains
    # candles.  This keeps blocked-data reporting independent of optional ML
    # packages while preserving the official engines for real analysis.
    from config.markets.contracts import MarketRequest
    from engines.forex.operational import ForexV16ReadOnly
    from shared_ai.consultation import SharedAI
    try:
        if market == "forex":
            bundle_snapshot_id = market_snapshot_id or make_snapshot_id({"market": market, "symbol": symbol, "m1_candles": candles, "m5_candles": m5_candles or []})
            aggregation_at = max(observed_at, datetime.now(timezone.utc))
            forex_m5 = _m5_confirmation_evidence(m5_candles or [], "NEUTRAL", aggregation_at,
                                                 bundle_snapshot_id, source="market_data.json:m5_candles")
            forex_m5.update({"snapshot_id": bundle_snapshot_id,
                             "aggregation_at_utc": aggregation_at.isoformat(),
                             "age_at_aggregation_seconds": forex_m5.get("closed_candle_age_seconds"),
                             "vote_source": "immutable_market_data_snapshot"})
            result = ForexV16ReadOnly(score_minimum=0).analyze(
                symbol, candles, {"source": "read-only gateway market_data.json",
                                 "snapshot_id": bundle_snapshot_id,
                                 "observed_at_epoch": observed_at.timestamp(),
                                 "m5_engine": forex_m5},
            )
            result["market"] = market
            result["m5_vote_evidence"] = forex_m5
            result.update(_analysis_timing(market, result, candles, observed_at, final_m1_timing))
            result["m5_confirmation"] = {"timeframe":"M5", "status":"not_required_for_forex",
                "confirmed":False, "m5_bias":forex_m5.get("m5_bias"),
                "m5_vote":forex_m5.get("m5_vote"), "reason":"FOREX_M5_DIRECTION_VOTE_ONLY",
                "closed_candle_age_seconds":forex_m5.get("closed_candle_age_seconds"),
                "snapshot_id":bundle_snapshot_id,"read_only":True,"execution_allowed":False}
            result = _apply_direction_veto(result)
            # Forex Supreme gates (forex book only; binary untouched).
            try:
                from core.forex_supreme import evaluate_forex_supreme
                supreme = evaluate_forex_supreme(result, candles, m5_candles or [],
                                                 at=observed_at,
                                                 events=_calendar_events())
                result["forex_supreme"] = supreme
                result["approved"] = supreme["approved"]
                result["user_message"] = supreme["user_message"]
            except Exception as exc:  # fail-closed: never approve on error
                result["forex_supreme"] = {"approved": False, "decision": "AGUARDAR",
                    "reasons": [f"FOREX_SUPREME_ERROR:{type(exc).__name__}"],
                    "read_only": True, "execution_allowed": False}
                result["approved"] = False
            result.update(_mode_contract(result))
            return _attach_advisory_evidence(result, symbol, candles, observed_at)
        m5_candles = m5_candles if isinstance(m5_candles, list) else []
        # The global immutable market_data.json snapshot is the common identity
        # used by Darts/XGBoost/TimesFM artifacts and the M1+M5 decision. A
        # standalone invocation (e.g. an offline unit test) falls back to a
        # deterministic per-symbol M1+M5 bundle identity.
        bundle_snapshot_id = market_snapshot_id or make_snapshot_id({
            "market": market, "symbol": symbol, "m1_candles": candles,
            "m5_candles": m5_candles,
        })
        # The counted M5 direction vote is bound to the immutable analysis
        # snapshot. Measure it immediately before aggregation; final timing data
        # is deliberately kept out of this vote's provenance.
        aggregation_at = max(observed_at, datetime.now(timezone.utc))
        m5_vote_evidence = _m5_confirmation_evidence(
            m5_candles, "NEUTRAL", aggregation_at, bundle_snapshot_id,
            source="market_data.json:m5_candles",
        )
        m5_vote_evidence.update({
            "snapshot_id": bundle_snapshot_id,
            "aggregation_at_utc": aggregation_at.isoformat(),
            "age_at_aggregation_seconds": m5_vote_evidence.get("closed_candle_age_seconds"),
            "vote_source": "immutable_market_data_snapshot",
        })
        consultation = SharedAI(score_minimum=0).consult(MarketRequest(
            market=market, symbol=symbol, timeframe="M1", candles=candles,
            account_mode="PRACTICE", metadata={
                "source": "read-only gateway market_data.json",
                "snapshot_id": bundle_snapshot_id,
                "observed_at_epoch": observed_at.timestamp(),
                "sniper_mode": os.getenv("SNIPER_MODE", "false").lower() == "true",
                "m5_engine": m5_vote_evidence,
            },
        ))
        chart_components = dict(consultation.components.get("component_status", {}))
        m5_direction = str(getattr(consultation, "direction", "NEUTRAL") or "NEUTRAL").upper()
        # Committee evidence remains attached to the frozen analysis snapshot.
        # Its M5 artifact is not overwritten by the subsequent timing refresh.
        m5_snapshot_confirmation = _m5_confirmation_evidence(
            m5_candles, m5_direction, aggregation_at, bundle_snapshot_id,
            source="market_data.json:m5_candles",
        )
        chart_components["m5"] = {
            "status": m5_snapshot_confirmation["status"],
            "reason": m5_snapshot_confirmation["reason"],
            "role": "confirmation",
            "confirmed": m5_snapshot_confirmation["confirmed"],
            "m5_bias": m5_snapshot_confirmation.get("m5_bias"),
            "m5_vote": m5_snapshot_confirmation.get("m5_vote"),
            "snapshot_id": bundle_snapshot_id,
            "source": "market_data.json:m5_candles",
            "timeframe": "M5",
            "read_only": True,
        }
        # Fresh final-refresh M5 is a separate entry-confirmation snapshot.
        # Missing, blocked, or cache-ambiguous data cannot fall back to the old
        # analysis M5 rows for entry approval.
        final_m5_payload = final_payload.get("m5") if isinstance(final_payload.get("m5"), dict) else {}
        final_m5_rows = _candles(final_m5_payload.get("candles"))
        final_m5_verified = _final_timing_verified(
            final_m5_payload, M5_ENTRY_MAX_CLOSED_AGE_SECONDS)
        entry_observed_at = max(observed_at, datetime.now(timezone.utc))
        if final_m5_verified:
            final_m5_snapshot_id = make_snapshot_id({
                "market": market, "symbol": symbol, "timeframe": "M5",
                "source": "final_timing.json:m5", "candles": final_m5_rows,
            })
            m5_evidence = _m5_confirmation_evidence(
                final_m5_rows, m5_direction, entry_observed_at, final_m5_snapshot_id,
                source=("final_timing.json:m5:" + (LIVE_BUFFER_SOURCE
                        if final_m5_payload.get("cache_used") is True
                        else DIRECT_FINAL_SOURCE)),
            )
            m5_evidence["analysis_snapshot_id"] = bundle_snapshot_id
            m5_evidence["timing_snapshot_id"] = final_m5_snapshot_id
        else:
            final_reason = str(final_m5_payload.get("reason") or "FINAL_M5_REFRESH_UNAVAILABLE")
            m5_evidence = {
                "timeframe": "M5", "status": "blocked", "confirmed": False,
                "m5_confirmed": False, "m5_bias": None, "m5_vote": None,
                "m5_bias_status": "blocked", "m5_confirmation_status": "blocked",
                "m5_confirmation_reason": final_reason, "reason": final_reason,
                "received_candles": len(final_m5_rows), "valid_closed_candles": 0,
                "latest_completed_candle_close_utc": final_m5_payload.get("latest_completed_candle_close_utc"),
                "closed_candle_age_seconds": final_m5_payload.get("closed_candle_age_seconds"),
                "snapshot_id": None, "analysis_snapshot_id": bundle_snapshot_id,
                "source": "final_timing.json:m5", "read_only": True,
                "execution_allowed": False,
            }
        m5_vote_entered = ((consultation.components.get("core_analysis", {}).get("direction_votes") or {})
                           .get("m5_engine") in {"CALL", "PUT"})
        m5_vote_evidence["entered_direction_votes"] = bool(m5_vote_entered)
        m5_vote_evidence["direction_vote"] = (consultation.components.get("core_analysis", {}).get("direction_votes") or {}).get("m5_engine")
        from core.trading_crew import crew_v16
        specialist_committee = crew_v16.evaluate(
            symbol, chart_components, bundle_snapshot_id, "M1+M5",
        )
        if market == "otc":
            # OTC IQ chart is authoritative; Darts/FinBERT are context only.
            chart_components.update(_auxiliary(symbol))
        vetoes = list(consultation.vetoes or [])
        missing_required = set(specialist_committee.get("missing_required") or [])
        snapshot_mismatch = specialist_committee.get("snapshot_mismatch") or []
        m5_data_unavailable_exception = (
            m5_evidence.get("status") == "blocked"
            and m5_evidence.get("reason") in M5_DATA_UNAVAILABLE_REASONS
            and missing_required.issubset({"m5"})
            and "m5" in missing_required
            and not snapshot_mismatch
        )
        consensus_ready = (
            specialist_committee.get("consensus") == "ready_for_fusion"
            and not snapshot_mismatch
            and not missing_required
        ) or m5_data_unavailable_exception
        m5_gate_passed = bool(m5_evidence.get("confirmed") is True or m5_data_unavailable_exception)
        if not m5_evidence["confirmed"] and not m5_data_unavailable_exception:
            veto = str(m5_evidence.get("reason") or "M5_NOT_CONFIRMED")
            if veto not in vetoes:
                vetoes.append(veto)
        if not consensus_ready:
            missing = specialist_committee.get("missing_required") or []
            veto = "AGENT_CONSENSUS_INCOMPLETE"
            if missing:
                veto += ":" + ",".join(missing)
            if veto not in vetoes:
                vetoes.append(veto)
        core_analysis = consultation.components.get("core_analysis", {})
        direction_report_fields = {
            key: core_analysis.get(key) for key in (
                "direction_observed", "direction_confirmed", "direction_source",
                "direction_votes", "direction_vote_reasons", "direction_vote_counts",
                "direction_valid_votes", "direction_required_votes", "direction_source_status",
                "direction_reason",
            )
        }
        result = {
            "market": market, "symbol": symbol, "status": "inference_ok",
            "approved": bool(consultation.approved and m5_gate_passed and consensus_ready), "score": consultation.score,
            "m5_data_unavailable_exception": bool(m5_data_unavailable_exception),
            **_score_report_fields(core_analysis),
            "direction_aggregation": core_analysis.get("direction_aggregation"),
            "probability": consultation.probability,
            "anomaly_score": consultation.anomaly_score,
            "vetoes": vetoes, "explanation": "; ".join(vetoes) if vetoes else consultation.explanation,
            "m5_confirmation": m5_evidence,
            "m5_vote_evidence": m5_vote_evidence,
            "m5_vote_entered_direction_votes": bool(m5_vote_entered),
            "decision_basis": "OTC_IQ_CHART_AUTHORITATIVE" if market == "otc" else "CORE_ENGINE",
            "chart_evidence": {"ema_cascade": "engine", "algorithmic_cycle": "engine",
                               "wick_rejection": "engine", "previous_candle": "engine",
                               "vsa": "engine", "m5_confirmation": "engine"} if market == "otc" else {},
            "components": chart_components,
            "specialist_committee": specialist_committee,
            "read_only": True, "execution_allowed": False, "executor_enabled": False,
            **_analysis_timing(market, direction_report_fields, candles, observed_at, final_m1_timing),
        }
        result = _apply_direction_veto(result)
        # Inconsistency veto (binary/OTC only): opposing marubozu + short
        # momentum against the direction blocks an otherwise approved
        # official signal and records it in shadow. Applied before the
        # mode contract so neither score mode can bypass it.
        result = _apply_inconsistency_veto(result, candles, observed_at)
        if market == "otc":
            direction = result.get("direction_calculated")
            result["shadow_policy"] = _shadow_policy(market, result.get("score"), direction, candles)
        result.update(_mode_contract(result))
        return _attach_advisory_evidence(result, symbol, candles, observed_at)
    except Exception as exc:
        reason = "ANALYSIS_ERROR:" + type(exc).__name__
        error_result = {"market": market, "symbol": symbol, "status": "blocked",
                        "reason": reason, "components": _blocked_components(reason),
                        "read_only": True, "execution_allowed": False, "executor_enabled": False,
                        **timing, **_mode_contract({"vetoes": [reason]})}
        if market in {"binary", "otc"}:
            error_result["m5_confirmation"] = {
                "timeframe": "M5", "status": "blocked", "confirmed": False,
                "reason": reason, "execution_allowed": False, "read_only": True,
            }
        return _attach_advisory_evidence(error_result, symbol, candles, observed_at)


def _analyse_with_fetch_status(market: str, symbol: str, symbol_data: dict[str, Any],
                               observed_at: datetime, final_timing: dict[str, Any] | None = None,
                               market_snapshot_id: str | None = None) -> dict[str, Any]:
    """Keep failed market-data pairs explicitly blocked in the final report."""
    fetch_status = symbol_data.get("fetch_status") if isinstance(symbol_data, dict) else None
    if isinstance(fetch_status, dict) and fetch_status.get("status") == "blocked":
        reason = str(fetch_status.get("reason") or "GATEWAY_FETCH_FAILED")
        result = _analyse(market, symbol, [], observed_at, final_timing,
                          [], market_snapshot_id)
        result["reason"] = reason
        result["vetoes"] = [reason]
        result["components"] = _blocked_components(reason)
        result["approved"] = False
        result["signal_actionable"] = False
        result["actionability_reasons"] = [reason]
        if market in {"binary", "otc"}:
            result["m5_confirmation"] = {
                "timeframe": "M5", "status": "blocked", "confirmed": False,
                "reason": reason, "received_candles": len(_candles(symbol_data.get("m5_candles"))),
                "execution_allowed": False, "read_only": True,
            }
        return result
    return _analyse(market, symbol, _candles(symbol_data.get("candles")), observed_at,
                    final_timing, _candles(symbol_data.get("m5_candles")), market_snapshot_id)


def main() -> int:
    report_started_epoch = time.time()
    run_started_at = datetime.now(timezone.utc).isoformat()
    job_started_epoch = None
    try:
        job_started_epoch = float(os.getenv("SCAN_JOB_STARTED_EPOCH", ""))
    except (TypeError, ValueError):
        pass
    sniper_mode = os.getenv("SNIPER_MODE", "false").lower() == "true"
    if sniper_mode:
        from scripts.sniper_mode import normalize_inputs, prepare_run
        requested = normalize_inputs(
            sniper_mode=True, symbols=os.getenv("SYMBOLS", "ALL_AVAILABLE"),
            market=os.getenv("MARKET", "binary"), fast_mode=os.getenv("FAST_MODE", "false"),
            include_otc=os.getenv("INCLUDE_OTC", "false"), otc_only=os.getenv("OTC_ONLY", "false"),
            no_score_mode=os.getenv("NO_SCORE_MODE", "false"),
        )
        os.environ["SYMBOLS"] = " ".join(requested)
        if os.getenv("SNIPER_RUN_PREPARED", "false").lower() != "true":
            prepare_run("reports")
    else:
        requested = os.getenv("SYMBOLS", "EURUSD GBPUSD USDJPY AUDUSD").replace(",", " ").split()
    include_otc = os.getenv("INCLUDE_OTC", "false").lower() == "true"
    otc_only = os.getenv("OTC_ONLY", "false").lower() == "true"
    path = Path("reports/market_data.json")
    market_data = json.loads(path.read_text()) if path.exists() else {}
    macro_path = Path("reports/macro_data.json")
    try:
        macro_data = json.loads(macro_path.read_text()) if macro_path.exists() else {
            "ok": False, "status": "unavailable",
            "reason": "MACRO_SNAPSHOT_UNAVAILABLE", "read_only": True,
        }
    except (OSError, json.JSONDecodeError):
        macro_data = {
            "ok": False, "status": "unavailable",
            "reason": "MACRO_SNAPSHOT_INVALID", "read_only": True,
        }
    final_path = Path("reports/final_timing.json")
    final_payload = json.loads(final_path.read_text()) if final_path.exists() else {}
    final_by_symbol = final_payload.get("symbols", {}) if isinstance(final_payload, dict) else {}
    by_symbol = market_data.get("symbols", {}) if isinstance(market_data, dict) else {}
    # Agent artifacts hash this exact frozen gateway payload. Carry that same
    # identity through the M1/M5 report instead of manufacturing a new ID that
    # merely labels stale or unrelated successful artifacts as current.
    market_snapshot_id = make_snapshot_id(market_data)
    if any(s.upper() in ("ALL", "ALL_AVAILABLE", "*") for s in requested):
        symbols = list(by_symbol.keys())
        if otc_only:
            symbols = [s for s in symbols if s.endswith("-OTC")]
    else:
        symbols = requested
    market_name = os.getenv("MARKET", "binary").lower()
    forex, binary = [], []
    observed_at = datetime.now(timezone.utc)
    run_forex = market_name in ("forex", "unified") and not otc_only
    run_real_binary = market_name in ("binary", "unified") and not otc_only
    run_otc = otc_only or market_name == "otc" or (include_otc and market_name in ("binary", "unified"))
    run_binary = run_real_binary or run_otc
    seen_otc: set[str] = set()
    pair_timings: list[dict[str, Any]] = []

    def append_otc(otc_symbol: str) -> None:
        if otc_symbol in seen_otc:
            return
        seen_otc.add(otc_symbol)
        otc_data = by_symbol.get(otc_symbol, {})
        binary.append(_analyse_with_fetch_status("otc", otc_symbol, otc_data, observed_at,
                               final_by_symbol.get(otc_symbol) or {}, market_snapshot_id))

    for raw_symbol in symbols:
        symbol = str(raw_symbol).upper()
        is_otc_symbol = symbol.endswith("-OTC")
        if otc_only:
            append_otc(symbol if is_otc_symbol else symbol + "-OTC")
            continue
        if is_otc_symbol:
            if run_otc:
                append_otc(symbol)
            continue

        symbol_data = by_symbol.get(symbol, {})
        candles = _candles(symbol_data.get("candles"))
        m5_candles = _candles(symbol_data.get("m5_candles"))
        if run_forex:
            forex.append(_analyse_with_fetch_status("forex", symbol, symbol_data, observed_at,
                                   final_by_symbol.get(symbol) or {}, market_snapshot_id))
        if run_real_binary:
            pair_started = time.perf_counter()
            analysis = _analyse_with_fetch_status("binary", symbol, symbol_data, observed_at,
                                   final_by_symbol.get(symbol) or {}, market_snapshot_id)
            pair_timings.append({"symbol": symbol, "duration_seconds": round(time.perf_counter() - pair_started, 3)})
            binary.append(analysis)
            if sniper_mode:
                # Early persistence consumes a deep copy of canonical output;
                # the approval itself and the report's analysis remain untouched.
                from scripts.sniper_mode import emit_approved_signal
                early_analysis = copy.deepcopy(analysis)
                _finalize_signal_actionability(early_analysis, datetime.now(timezone.utc), sniper_mode=True)
                emit_approved_signal(
                    early_analysis, reports_dir="reports", run_id=os.getenv("GITHUB_RUN_ID"),
                )
        if run_otc:
            append_otc(symbol + "-OTC")

    # Enrich advisory candle filters with the gateway payout snapshot when
    # available (unknown payout stays None and never blocks anything).
    payouts = market_data.get("payouts") if isinstance(market_data, dict) else None
    if isinstance(payouts, dict) and payouts:
        try:
            from core.candle_filters import payout_ok as _payout_ok
            for analysis in forex + binary:
                entry = payouts.get(str(analysis.get("symbol") or ""))
                value = entry.get("payout") if isinstance(entry, dict) else entry
                filters = analysis.get("candle_filters")
                if isinstance(filters, dict) and value is not None:
                    filters["payout"] = _numeric(value)
                    filters["payout_ok"] = _payout_ok(value)
        except Exception:
            pass  # advisory enrichment must never break the report

    # Finalize actionability only after every pair and specialist has completed.
    # Engine approval remains visible, while stale M1/M5 timing cannot be shown
    # as a currently usable entry.
    all_analyses = forex + binary
    actionability_checked_at = datetime.now(timezone.utc)
    for analysis in all_analyses:
        _finalize_signal_actionability(analysis, actionability_checked_at, sniper_mode=sniper_mode)
    # Approved candidates blocked only by queue-aged final M1 get one fresh
    # per-symbol fetch and a re-check at publication time (90s ceiling
    # unchanged; truly stale data stays blocked).
    _refresh_stale_candidates(binary)
    for analysis in binary:
        add_signal_fields(analysis, actionability_checked_at.isoformat())
    # Fast publication path: delivery validity is decided NOW, before the
    # advisory manifests/dashboard below. A signal whose entry (binary/OTC)
    # or setup validity (Forex) no longer has the publication margin is
    # recorded expired and can never be published as actionable.
    enforce_delivery_validity(all_analyses, now_epoch=time.time())
    signal_collections = build_signal_collections(binary)

    # Build every agent view from the actual component records on each analysis.
    # This prevents a separately maintained dashboard from overstating execution.
    manifests_by_market: dict[str, list[dict[str, Any]]] = {}
    for analysis in all_analyses:
        manifest = evidence_manifest(
            analysis.get("components"), expected_snapshot_id=market_snapshot_id,
        )
        analysis["evidence_manifest"] = manifest
        manifests_by_market.setdefault(str(analysis.get("market", "unknown")), []).append(manifest)

    agent_dashboard = {
        "forex": _agent_dashboard([a for a in all_analyses if a.get("market") == "forex"], "forex"),
        "binary": _agent_dashboard([a for a in all_analyses if a.get("market") == "binary"], "binary"),
        "otc": _agent_dashboard([a for a in all_analyses if a.get("market") == "otc"], "otc"),
    }

    # Expose the mode contract on every symbol, including blocked symbols, so
    # consumers cannot mistake a NO_SCORE_MODE lane for a data/timing bypass.
    mode_gates = {
        "score_mode": {"score_gate": "enforced", "threshold": TRADING_CONFIG.diamond_threshold, "other_gates": "enforced"},
        "no_score_mode": {"score_gate": "bypassed_only", "threshold": TRADING_CONFIG.diamond_threshold, "other_gates": "enforced",
                           "ignored_vetoes": ["SCORE_BELOW_MINIMUM"]},
    }
    for analysis in forex + binary:
        analysis.setdefault("gates", mode_gates)

    ranked = [a for a in binary if isinstance(a.get("score"), (int, float))]
    ranked.sort(key=lambda a: float(a["score"]), reverse=True)
    best_candidate = ranked[0] if ranked else None
    actionable_ranked = [a for a in ranked if a.get("signal_actionable") is True]
    best_actionable_candidate = actionable_ranked[0] if actionable_ranked else None
    result = {
        "schema_version": "2.3", "timestamp_utc": actionability_checked_at.isoformat(),
        "pipeline_latency": {
            "observed_at_utc": observed_at.isoformat(),
            "actionability_checked_at_utc": actionability_checked_at.isoformat(),
            "analysis_seconds": round(
                actionability_checked_at.timestamp() - observed_at.timestamp(), 3),
            "note": "fetch/analysis precede observed_at; entry lead and "
                    "publication margin cover report->summary->issue->poll->chat",
        },
        "commit": os.getenv("GITHUB_SHA"), "workflow_run_id": os.getenv("GITHUB_RUN_ID"),
        "mode": "read_only", "read_only": True,
        "execution_allowed": False, "executor_enabled": False,
        "forex": {"status": "completed" if run_forex else "not_requested", "analyses": forex,
                  "supreme_ranking": __import__("core.forex_supreme", fromlist=["rank_forex"]).rank_forex(forex) if run_forex else None},
        "binary": {"status": "completed" if run_binary else "not_requested",
                   "market_label": "OTC" if (run_otc and not run_real_binary) else "REAL",
                   "analyses": binary},
        "market_data": market_data,
        "macro_data": macro_data,
        "agent_dashboard": agent_dashboard,
        "evidence_manifest_by_market": manifests_by_market,
        "inputs": {"symbols": symbols, "include_otc": include_otc, "otc_only": otc_only, "source": "Render read-only gateway"},
        "filters": {"score_minimum": TRADING_CONFIG.diamond_threshold,
                    "diamond_threshold": TRADING_CONFIG.diamond_threshold,
                    "supreme_threshold": TRADING_CONFIG.supreme_threshold,
                    "noise_threshold": TRADING_CONFIG.noise_threshold,
                    "zero_gale": True, "payout_minimum": TRADING_CONFIG.payout_minimum},
        "gates": {
            "score_mode": {"score_gate": "enforced", "threshold": TRADING_CONFIG.diamond_threshold,
                           "other_gates": "enforced"},
            "no_score_mode": {"score_gate": "bypassed_only", "threshold": TRADING_CONFIG.diamond_threshold,
                               "other_gates": "enforced",
                               "ignored_vetoes": ["SCORE_BELOW_MINIMUM"]},
            "global": {"stale": "enforced", "timing": "enforced",
                        "anomaly": "enforced", "conflict": "enforced",
                        "data": "enforced", "confluence": "enforced",
                        "current_actionability": "final M1 freshness, M5 freshness, and future sniper window"},
        },
        "best_candidate": best_candidate,
        "best_candidate_note": "Ranking only; does not approve a trade. Score and all vetoes remain mandatory.",
        "best_actionable_candidate": best_actionable_candidate,
        "best_actionable_candidate_note": "Only non-null when official gates and final live timing checks pass.",
        **signal_collections,
        "note": "Analysis only. No executor, broker order method, buy/sell primitive, or authorization path is called.",
    }
    Path("reports").mkdir(exist_ok=True)
    Path("reports/latest_scan.json").write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n")
    if sniper_mode:
        from scripts.sniper_mode import write_timing_report
        write_timing_report(
            reports_dir="reports", started_epoch=report_started_epoch,
            started_at_utc=run_started_at, pair_timings=pair_timings,
            market_data=market_data, run_id=os.getenv("GITHUB_RUN_ID"),
            job_started_epoch=job_started_epoch,
        )
    print("unified_readonly_scan=OK", len(forex), len(binary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
