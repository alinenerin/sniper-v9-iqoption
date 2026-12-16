"""
TIMESFM BRIDGE V3.1 - NATIVO GHA
TimesFM 2.5 200M rodando em CPU (~1.5GB RAM)
GitHub Actions: 7GB RAM disponivel

Reliability notes (2026-12-16):
- Batch forecasting: one model.forecast call for all symbols.
- Direction threshold calibrated to each series' own M1 volatility.
  The old fixed 0.05% threshold over 4 candles was far above typical
  FX M1 moves, so the model almost always answered NEUTRAL with
  confidence ~0 even when it ran correctly.
- Fail-closed: only source == "TIMESFM_REAL" counts as a real forecast.
  Cached/fallback output is never relabelled as real.
"""

import math
import os
import json
import numpy as np
from datetime import datetime

MIN_SAMPLES = 100
MAX_CONTEXT = 512
# Volatility calibration for the direction threshold.
# Typical FX M1 per-candle return volatility is ~0.005-0.02%. The
# threshold for an h-candle forecast scales with sqrt(h):
#   threshold_pct = clamp(K * vol_pct * sqrt(horizon), FLOOR, CEILING)
# With vol=0.01% and horizon=4: 0.5*0.01*2 = 0.01% (vs old fixed 0.05%).
THRESHOLD_K = 0.5
THRESHOLD_FLOOR_PCT = 0.004
THRESHOLD_CEILING_PCT = 0.03
VOLATILITY_WINDOW = 120


def _clean_prices(prices):
    """Return finite positive floats, or None if the series is unusable."""
    if prices is None:
        return None
    try:
        values = [float(p) for p in prices]
    except (TypeError, ValueError):
        return None
    values = [v for v in values if math.isfinite(v) and v > 0]
    return values or None


def volatility_pct(prices, window=VOLATILITY_WINDOW):
    """Robust per-candle return volatility in percent (MAD-based).

    Uses median absolute deviation of percentage returns over the last
    `window` candles, scaled to a standard-deviation equivalent
    (1.4826 * MAD). Returns None when there is not enough data.
    """
    values = _clean_prices(prices)
    if not values or len(values) < 20:
        return None
    tail = values[-(window + 1):]
    returns = np.array(
        [(tail[i] / tail[i - 1] - 1.0) * 100.0 for i in range(1, len(tail))],
        dtype=np.float64,
    )
    if returns.size < 10:
        return None
    median = float(np.median(returns))
    mad = float(np.median(np.abs(returns - median)))
    vol = 1.4826 * mad
    if vol <= 0:
        # Flat/quantized series: fall back to plain std, still robust enough.
        vol = float(np.std(returns))
    return vol if vol > 0 and math.isfinite(vol) else None


def direction_threshold_pct(vol_pct, horizon=4):
    """Calibrated direction threshold in percent for an h-candle forecast."""
    if vol_pct is None or not math.isfinite(vol_pct) or vol_pct <= 0:
        return THRESHOLD_CEILING_PCT
    raw = THRESHOLD_K * float(vol_pct) * math.sqrt(max(1, int(horizon)))
    return min(THRESHOLD_CEILING_PCT, max(THRESHOLD_FLOOR_PCT, raw))


def classify_variation(variation_pct, vol_pct, horizon=4):
    """Map forecast variation to (direction, confidence, threshold_pct).

    Confidence scales with |variation| / threshold: at the threshold it
    is ~0.62, at 2x ~0.80, at 3x+ ~0.90, capped at 0.95. NEUTRAL keeps
    a low confidence (<= 0.5) so it never looks like a strong opinion.
    """
    threshold = direction_threshold_pct(vol_pct, horizon)
    var = float(variation_pct)
    ratio = abs(var) / threshold if threshold > 0 else 0.0
    if var > threshold:
        direction = "UP"
    elif var < -threshold:
        direction = "DOWN"
    else:
        direction = "NEUTRAL"
    if direction == "NEUTRAL":
        confidence = 0.5 * min(1.0, ratio)
    else:
        confidence = min(0.95, 0.5 + 0.45 * (1.0 - math.exp(-(ratio - 1.0))))
        confidence = max(0.55, confidence)
    return direction, round(float(confidence), 4), round(float(threshold), 6)


class TimesFMBridge:
    """Bridge V3.1 com TimesFM 2.5 200M rodando real no GHA.

    The model is process-wide: loading one 1.5GB checkpoint per symbol can
    exhaust the GitHub runner during report assembly.
    """
    _shared_model = None
    _shared_model_loaded = False

    def __init__(self, json_path="previsao_timesfm.json"):
        self.json_path = json_path
        self.alt_path = "timesfm_previsao.json"
        self.model = None
        self.max_age = 7200
        self._model_loaded = False

    def _load_model(self):
        """Carrega o TimesFM 2.5 200M real do HuggingFace."""
        if TimesFMBridge._shared_model_loaded:
            self.model = TimesFMBridge._shared_model
            self._model_loaded = True
            return True
        try:
            import timesfm
            print("[TIMESFM] Carregando 2.5 200M...")
            import torch
            torch.set_float32_matmul_precision("high")
            model_cls = getattr(timesfm, "TimesFM_2p5_200M_torch", None)
            model_id = "google/timesfm-2.5-200m-pytorch"
            if model_cls is None:
                model_cls = getattr(timesfm, "TimesFM_2p0_200M_torch", None)
                model_id = "google/timesfm-2.0-200m-pytorch"
            if model_cls is None:
                raise RuntimeError("TIMESFM_TORCH_MODEL_CLASS_UNAVAILABLE")
            self.model = model_cls.from_pretrained(model_id)
            self.model.compile(timesfm.ForecastConfig(
                max_context=1024, max_horizon=256,
                normalize_inputs=True, use_continuous_quantile_head=True,
                force_flip_invariance=True, infer_is_positive=True,
                fix_quantile_crossing=True,
            ))
            TimesFMBridge._shared_model = self.model
            TimesFMBridge._shared_model_loaded = True
            self._model_loaded = True
            print("[TIMESFM] Modelo carregado!")
            return True
        except ImportError:
            print("[TIMESFM] timesfm nao instalado")
            return False
        except Exception as e:
            print(f"[TIMESFM] Erro: {e}")
            return False

    def _load_cached(self):
        """Tenta carregar previsao salva em JSON."""
        for path in [self.json_path, self.alt_path]:
            if os.path.exists(path):
                try:
                    with open(path) as f:
                        data = json.load(f)
                    if "timestamp" in data:
                        t = datetime.strptime(
                            data["timestamp"], "%Y-%m-%d %H:%M:%S"
                        )
                        idade = (datetime.now() - t).total_seconds()
                        if idade <= self.max_age:
                            return data
                except Exception:
                    pass
        return None

    def _fallback(self, prices=None):
        """Fallback com regressao linear. Nunca conta como previsão real."""
        direction = "NEUTRAL"
        confidence = 0.5
        values = _clean_prices(prices)
        if values and len(values) > 10:
            p = values[-10:]
            slope = (p[-1] - p[0]) / len(p)
            if slope > 0.0001:
                direction = "UP"
                confidence = min(0.5 + abs(slope) * 100, 0.85)
            elif slope < -0.0001:
                direction = "DOWN"
                confidence = min(0.5 + abs(slope) * 100, 0.85)
        return {
            "direction": direction,
            "confidence": round(confidence, 4),
            "source": "FALLBACK",
        }

    @staticmethod
    def _blocked(symbol, reason, samples=0):
        return {
            "symbol": symbol,
            "status": "blocked",
            "reason": reason,
            "direction": "NEUTRAL",
            "confidence": 0.0,
            "source": None,
            "samples": samples,
            "read_only": True,
            "execution_allowed": False,
        }

    def forecast_batch(self, price_histories, horizon=4):
        """Forecast many symbols in ONE model call.

        price_histories: dict symbol -> list of close prices.
        Returns dict symbol -> result. Valid series get
        {status: inference_ok, direction, confidence, source:
        TIMESFM_REAL, forecast_variation_pct, volatility_pct,
        threshold_pct, samples}. Invalid/short series and model
        failures get {status: blocked, reason, ...} without affecting
        the other symbols. Fallback output is never returned as real.
        """
        horizon = max(1, int(horizon))
        results = {}
        valid = {}
        for symbol, prices in (price_histories or {}).items():
            values = _clean_prices(prices)
            if not values or len(values) < MIN_SAMPLES:
                results[symbol] = self._blocked(
                    symbol, "INSUFFICIENT_CANDLES",
                    samples=len(values) if values else 0)
            else:
                valid[symbol] = values[-MAX_CONTEXT:]

        if not valid:
            return results

        if not self._load_model() or self.model is None:
            for symbol, values in valid.items():
                results[symbol] = self._blocked(
                    symbol, "TIMESFM_MODEL_UNAVAILABLE", samples=len(values))
            return results

        symbols = list(valid.keys())
        inputs = [np.array(valid[s], dtype=np.float32) for s in symbols]
        try:
            out = self.model.forecast(horizon=horizon, inputs=inputs)
            point = out[0] if isinstance(out, (tuple, list)) else out
            point = np.asarray(point, dtype=np.float64)
            if point.ndim == 1:
                point = point.reshape(1, -1)
            if point.ndim != 2 or point.shape[0] != len(symbols) or point.shape[1] < 1:
                raise RuntimeError(
                    f"TIMESFM_UNEXPECTED_OUTPUT_SHAPE:{point.shape}")
        except Exception as exc:
            print(f"[TIMESFM] Erro no batch: {exc}")
            for symbol in symbols:
                results[symbol] = self._blocked(
                    symbol, f"TIMESFM_FORECAST_FAILED:{type(exc).__name__}",
                    samples=len(valid[symbol]))
            return results

        for idx, symbol in enumerate(symbols):
            values = valid[symbol]
            last = float(values[-1])
            predicted = float(point[idx, -1])
            if not math.isfinite(predicted) or last <= 0:
                results[symbol] = self._blocked(
                    symbol, "TIMESFM_INVALID_FORECAST_VALUE",
                    samples=len(values))
                continue
            variation_pct = (predicted - last) / last * 100.0
            vol = volatility_pct(values)
            direction, confidence, threshold = classify_variation(
                variation_pct, vol, horizon)
            results[symbol] = {
                "symbol": symbol,
                "status": "inference_ok",
                "reason": None,
                "direction": direction,
                "confidence": confidence,
                "source": "TIMESFM_REAL",
                "forecast_variation_pct": round(float(variation_pct), 6),
                "volatility_pct": round(float(vol), 6) if vol else None,
                "threshold_pct": threshold,
                "horizon": horizon,
                "samples": len(values),
                "read_only": True,
                "execution_allowed": False,
            }
        return results

    def forecast_next_candle(self, price_history=None):
        """Preve as proximos candles com TimesFM real (um símbolo).

        Mantém o contrato antigo: só source == TIMESFM_REAL é previsão
        real; cache/fallback continuam rotulados como tal.
        """
        cached = self._load_cached()
        if cached is not None:
            return {
                "direction": cached.get("direcao", "NEUTRAL"),
                "confidence": cached.get("confianca", 0.5),
                "source": "TIMESFM_CACHED",
            }

        values = _clean_prices(price_history)
        if values and len(values) >= MIN_SAMPLES:
            result = self.forecast_batch({"_single": values}, horizon=4)["_single"]
            if result.get("source") == "TIMESFM_REAL":
                return {
                    "direction": result["direction"],
                    "confidence": result["confidence"],
                    "source": "TIMESFM_REAL",
                    "forecast_variation_pct": result["forecast_variation_pct"],
                    "volatility_pct": result["volatility_pct"],
                    "threshold_pct": result["threshold_pct"],
                }

        return self._fallback(price_history)

    def validate_with_google_brain(self, signal_direction, price_history=None):
        """Voto de Minerva."""
        forecast = self.forecast_next_candle(price_history)
        if forecast["direction"] == "NEUTRAL":
            return True, "TimesFM NEUTRAL - Sniper decide"
        if signal_direction == "CALL" and forecast["direction"] == "UP":
            return True, f"TimesFM CONFIRMA ({forecast['confidence']*100:.0f}%)"
        if signal_direction == "PUT" and forecast["direction"] == "DOWN":
            return True, f"TimesFM CONFIRMA ({forecast['confidence']*100:.0f}%)"
        return False, f"VETO: TimesFM {forecast['direction']} vs {signal_direction}"
