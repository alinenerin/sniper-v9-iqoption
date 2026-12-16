"""Camada rápida de vigilância (somente leitura).

Leitura leve dos 10 pares sobre o snapshot quente do gateway, para detectar
candidato e só então chamar a confirmação pesada (scan completo). Não aprova
sinal, não executa ordem: candidato aqui é apenas gatilho de confirmação.

Fail-closed: par que não passa na validação estrita existente
(select_ready_symbols) entra como bloqueado, nunca como candidato.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.candle_filters import evaluate_candle_filters  # noqa: E402
from core.market_schedule import market_for_datetime  # noqa: E402
from market_data_contract import closed_candles  # noqa: E402
from scripts.warm_readonly_gateway import SYMBOLS, request_json, select_ready_symbols  # noqa: E402

DEFAULT_THRESHOLD = 70.0
OTC_SYMBOLS = tuple(symbol + "-OTC" for symbol in SYMBOLS)
# Rota direta OTC (sem warm stream): histórico mínimo p/ cascata EMA200 M1
# e direção M5, frescor medido do fechamento (mesma semântica do sistema).
OTC_MIN_M1_CLOSED = 200
OTC_MIN_M5_CLOSED = 25
OTC_M1_MAX_CLOSE_AGE = 90.0
OTC_M5_MAX_CLOSE_AGE = 360.0


def _closes(candles) -> list[float]:
    out = []
    for c in candles or []:
        try:
            out.append(float(c["close"]))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _momentum_direction(closes: list[float], window: int = 5) -> str | None:
    if len(closes) <= window:
        return None
    delta = closes[-1] - closes[-1 - window]
    if delta > 0:
        return "CALL"
    if delta < 0:
        return "PUT"
    return None


def evaluate_pair(symbol: str, pair: dict, threshold: float = DEFAULT_THRESHOLD) -> dict:
    m1_candles = (pair.get("m1") or {}).get("candles") or []
    m5_candles = (pair.get("m5") or {}).get("candles") or []
    filters = evaluate_candle_filters(m1_candles)
    ema = filters["ema_cascade"]
    m5_filters = evaluate_candle_filters(m5_candles)
    m5_ema = m5_filters["ema_cascade"]
    momentum = _momentum_direction(_closes(m1_candles))

    direction = ema.get("direction")
    components: dict[str, float] = {}
    # EMA cascade M1: até 35 pontos pela força (x/4)
    components["ema_m1"] = round(35.0 * (ema.get("strength", 0) / 4.0), 2) if direction else 0.0
    # Direção M5 alinhada: 25
    components["m5_aligned"] = 25.0 if direction and m5_ema.get("direction") == direction else 0.0
    # Momentum M1 alinhado: 20
    components["momentum"] = 20.0 if direction and momentum == direction else 0.0
    # Filtro de candle alinhado (marubozu ou rejeição de pavio): 20
    candle_dir = None
    if filters["marubozu"].get("detected"):
        candle_dir = filters["marubozu"].get("direction")
    elif filters["wick_rejection"].get("detected"):
        candle_dir = filters["wick_rejection"].get("direction")
    components["candle_filter"] = 20.0 if direction and candle_dir == direction else 0.0

    score = round(sum(components.values()), 2)
    clear = bool(direction) and m5_ema.get("direction") == direction
    return {
        "symbol": symbol,
        "direction": direction if clear else None,
        "fast_score": score,
        "components": components,
        "ema_strength": ema.get("strength"),
        "m5_direction": m5_ema.get("direction"),
        "momentum_direction": momentum,
        "candle_filter_direction": candle_dir,
        "candidate": bool(clear and score >= threshold),
        "threshold": threshold,
    }


def evaluate_snapshot(snapshot: dict, threshold: float = DEFAULT_THRESHOLD,
                      symbols=SYMBOLS) -> dict:
    ready, blocked = select_ready_symbols(snapshot, symbols)
    pairs = snapshot.get("symbols") if isinstance(snapshot.get("symbols"), dict) else {}
    results = []
    for symbol in symbols:
        if symbol in blocked:
            results.append({"symbol": symbol, "candidate": False, "blocked": True,
                            "errors": blocked[symbol], "fast_score": None,
                            "direction": None})
        else:
            row = evaluate_pair(symbol, pairs.get(symbol) or {}, threshold)
            row["blocked"] = False
            results.append(row)
    candidates = [r for r in results if r.get("candidate")]
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "market": "unified",
        "market_label": "REAL",
        "threshold": threshold,
        "ready_symbols": ready,
        "candidates": candidates,
        "has_candidate": bool(candidates),
        "pairs": results,
        "read_only": True,
        "execution_allowed": False,
    }


def fetch_direct_candles(symbol: str, interval: int, count: int) -> list:
    """Candles diretos do gateway (sem cache/warm stream), somente leitura."""
    query = urllib.parse.urlencode({"symbol": symbol, "interval": interval,
                                    "count": count, "cache": "false",
                                    "fresh": "true"})
    payload = request_json("/api/market/candles?" + query, timeout=45)
    rows = payload.get("candles") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else []


def _otc_pair_errors(m1_closed: list, m5_closed: list, now: float) -> list[str]:
    errors = []
    if len(m1_closed) < OTC_MIN_M1_CLOSED:
        errors.append(f"M1_CANDLES_INCOMPLETE:{len(m1_closed)}<{OTC_MIN_M1_CLOSED}")
    elif now - (float(m1_closed[-1]["timestamp"]) + 60) > OTC_M1_MAX_CLOSE_AGE:
        errors.append("M1_STALE")
    if len(m5_closed) < OTC_MIN_M5_CLOSED:
        errors.append(f"M5_CANDLES_INCOMPLETE:{len(m5_closed)}<{OTC_MIN_M5_CLOSED}")
    elif now - (float(m5_closed[-1]["timestamp"]) + 300) > OTC_M5_MAX_CLOSE_AGE:
        errors.append("M5_STALE")
    return errors


def evaluate_otc(fetch=fetch_direct_candles, threshold: float = DEFAULT_THRESHOLD,
                 symbols=OTC_SYMBOLS, now: float | None = None) -> dict:
    """Vigilância OTC pela rota direta; fail-closed por par, sem candidato
    sem candles fechados frescos suficientes. Mesma fórmula do livro real."""
    observed = time.time() if now is None else float(now)
    results, ready = [], []
    for symbol in symbols:
        try:
            m1_closed = closed_candles(fetch(symbol, 60, 260), 60, now=observed)
            m5_closed = closed_candles(fetch(symbol, 300, 60), 300, now=observed)
            errors = _otc_pair_errors(m1_closed, m5_closed, observed)
        except Exception as exc:  # fail-closed: sem dado, sem candidato
            m1_closed = m5_closed = []
            errors = [f"FETCH_FAILED:{type(exc).__name__}"]
        if errors:
            results.append({"symbol": symbol, "candidate": False, "blocked": True,
                            "errors": errors, "fast_score": None, "direction": None,
                            "market": "otc"})
            continue
        ready.append(symbol)
        row = evaluate_pair(symbol, {"m1": {"candles": m1_closed},
                                     "m5": {"candles": m5_closed}}, threshold)
        row.update({"blocked": False, "market": "otc"})
        results.append(row)
    candidates = [r for r in results if r.get("candidate")]
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "market": "otc",
        "market_label": "OTC",
        "threshold": threshold,
        "ready_symbols": ready,
        "candidates": candidates,
        "has_candidate": bool(candidates),
        "pairs": results,
        "read_only": True,
        "execution_allowed": False,
    }



def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Vigilância rápida somente leitura")
    parser.add_argument("--threshold", type=float,
                        default=float(os.getenv("FAST_WATCH_THRESHOLD", DEFAULT_THRESHOLD)))
    parser.add_argument("--output", default="reports/fast_watch.json")
    parser.add_argument("--market", choices=("auto", "otc", "unified"),
                        default=os.getenv("FAST_WATCH_MARKET", "auto"),
                        help="auto = regra de horário (OTC seg-sex 16h+, fim de semana)")
    args = parser.parse_args(argv)
    schedule = market_for_datetime()
    market = schedule["market"] if args.market == "auto" else args.market
    query = urllib.parse.urlencode({"pairs": ",".join(SYMBOLS)})
    try:
        if market == "otc":
            result = evaluate_otc(threshold=args.threshold)
            result["schedule"] = schedule
            out = Path(args.output)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            print(json.dumps({"market": "otc", "market_label": "OTC",
                              "has_candidate": result["has_candidate"],
                              "candidates": [c["symbol"] for c in result["candidates"]],
                              "ready": len(result["ready_symbols"]),
                              "read_only": True, "execution_allowed": False},
                             ensure_ascii=False))
            return 0
        request_json("/api/market/prewarm?" + query, timeout=45)
        snapshot = request_json("/api/market/warm_snapshot?" + query, timeout=45)
    except Exception as exc:  # fail-closed: sem dado, sem candidato
        result = {"generated_at_utc": datetime.now(timezone.utc).isoformat(),
                  "threshold": args.threshold, "ready_symbols": [],
                  "candidates": [], "has_candidate": False, "pairs": [],
                  "error": type(exc).__name__,
                  "read_only": True, "execution_allowed": False}
    else:
        result = evaluate_snapshot(snapshot, args.threshold)
        result["schedule"] = schedule
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"market": result.get("market", "unified"),
                      "market_label": result.get("market_label", "REAL"),
                      "has_candidate": result["has_candidate"],
                      "candidates": [c["symbol"] for c in result["candidates"]],
                      "ready": len(result["ready_symbols"]),
                      "read_only": True, "execution_allowed": False},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
