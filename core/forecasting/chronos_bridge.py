"""CHRONOS-2 BRIDGE — consultivo/sombra, somente leitura.

Amazon Chronos-2 (amazon/chronos-2, ~120M, Apache-2.0) rodando em CPU
no GitHub Actions como segunda opinião de previsão ao lado do TimesFM.

Regras (espelham o google_timesfm_bridge pós-correção):
- Batch: uma chamada de previsão para todos os símbolos.
- Limiar de direção calibrado pela volatilidade M1 da própria série
  (helpers importados do bridge TimesFM — mesma fórmula, sem duplicar).
- Fail-closed: só source == "CHRONOS2_REAL" é previsão real. Pacote ou
  modelo indisponível => blocked com motivo, nunca fallback disfarçado.
- NÃO entra no score/comitê ainda: é sombra para medir concordância
  com TimesFM/SMC/M5 antes de ganhar qualquer peso.
- Import preguiçoso: sem chronos-forecasting/torch instalados, o módulo
  importa normalmente e forecast_batch degrada para blocked.
"""

import math

import numpy as np

from core.forecasting.google_timesfm_bridge import (
    MAX_CONTEXT,
    MIN_SAMPLES,
    _clean_prices,
    classify_variation,
    volatility_pct,
)

MODEL_ID = "amazon/chronos-2"
QUANTILE_LEVELS = [0.1, 0.5, 0.9]
_MEDIAN_INDEX = 1


def _extract_median_last(series_output, horizon):
    """Extrai a mediana do último passo de uma saída do Chronos.

    Formatos aceitos (variam por método/versão do pacote):
    - predict_quantiles: array (horizon, n_quantiles)
    - predict Chronos-2: array (n_variates=1, n_quantiles, horizon)
    - vetor simples (horizon,)
    Retorna float ou None se o formato for irreconhecível.
    """
    try:
        arr = np.asarray(series_output, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if arr.size == 0:
        return None
    if arr.ndim == 3:
        # (variates, quantiles, horizon)
        if arr.shape[2] >= 1 and arr.shape[1] > _MEDIAN_INDEX:
            value = float(arr[0, _MEDIAN_INDEX, -1])
        elif arr.shape[1] >= 1 and arr.shape[2] > _MEDIAN_INDEX:
            value = float(arr[0, -1, _MEDIAN_INDEX])
        else:
            return None
    elif arr.ndim == 2:
        if arr.shape[0] == horizon and arr.shape[1] > _MEDIAN_INDEX:
            value = float(arr[-1, _MEDIAN_INDEX])
        elif arr.shape[1] == horizon and arr.shape[0] > _MEDIAN_INDEX:
            value = float(arr[_MEDIAN_INDEX, -1])
        else:
            return None
    elif arr.ndim == 1:
        value = float(arr[-1])
    else:
        return None
    return value if math.isfinite(value) else None


class ChronosBridge:
    """Bridge Chronos-2 com modelo compartilhado por processo."""

    _shared_model = None
    _shared_model_loaded = False

    def __init__(self, model_id=MODEL_ID):
        self.model_id = model_id
        self.model = None
        self._model_loaded = False
        self._load_error = None

    def _load_model(self):
        """Carrega o Chronos-2 real do HuggingFace (preguiçoso, CPU)."""
        if ChronosBridge._shared_model_loaded:
            self.model = ChronosBridge._shared_model
            self._model_loaded = True
            return True
        if self.model is not None:  # modelo injetado (testes)
            self._model_loaded = True
            return True
        try:
            from chronos import Chronos2Pipeline
        except Exception as exc:
            self._load_error = f"CHRONOS_PACKAGE_UNAVAILABLE:{type(exc).__name__}"
            print(f"[CHRONOS] pacote indisponível: {exc}")
            return False
        try:
            print("[CHRONOS] Carregando Chronos-2 (CPU)...")
            self.model = Chronos2Pipeline.from_pretrained(
                self.model_id, device_map="cpu")
            ChronosBridge._shared_model = self.model
            ChronosBridge._shared_model_loaded = True
            self._model_loaded = True
            print("[CHRONOS] Modelo carregado!")
            return True
        except Exception as exc:
            self._load_error = f"CHRONOS_MODEL_LOAD_FAILED:{type(exc).__name__}"
            print(f"[CHRONOS] Erro ao carregar: {exc}")
            return False

    @staticmethod
    def _blocked(symbol, reason, samples=0):
        return {
            "symbol": symbol,
            "status": "blocked",
            "reason": reason,
            "direction": "NEUTRAL",
            "confidence": 0.0,
            "source": None,
            "variation_pct": None,
            "forecast_variation_pct": None,
            "samples": samples,
            "role": "advisory_shadow",
            "read_only": True,
            "execution_allowed": False,
        }

    def _predict_medians(self, symbols, valid, horizon):
        """Uma chamada ao pipeline; retorna {symbol: mediana_final}."""
        inputs = []
        try:
            import torch
            inputs = [torch.tensor(valid[s], dtype=torch.float32)
                      for s in symbols]
        except Exception:
            inputs = [list(valid[s]) for s in symbols]

        if hasattr(self.model, "predict_quantiles"):
            out = self.model.predict_quantiles(
                inputs,
                prediction_length=horizon,
                quantile_levels=QUANTILE_LEVELS,
            )
            # predict_quantiles retorna (quantiles, mean) nas versões 2.x
            quantiles = out[0] if isinstance(out, (tuple, list)) and out \
                and isinstance(out[0], (list, tuple)) else out
        elif hasattr(self.model, "predict"):
            quantiles = self.model.predict(
                inputs, prediction_length=horizon)
        else:
            raise RuntimeError("CHRONOS_PIPELINE_API_UNAVAILABLE")

        if isinstance(quantiles, np.ndarray) and quantiles.ndim == 4:
            quantiles = [quantiles[i] for i in range(quantiles.shape[0])]
        if not isinstance(quantiles, (list, tuple)) \
                or len(quantiles) != len(symbols):
            raise RuntimeError("CHRONOS_UNEXPECTED_OUTPUT")
        medians = {}
        for symbol, series_output in zip(symbols, quantiles):
            # Tensores torch -> numpy sem importar torch aqui.
            if hasattr(series_output, "detach"):
                series_output = series_output.detach().cpu().numpy()
            medians[symbol] = _extract_median_last(series_output, horizon)
        return medians

    def forecast_batch(self, price_histories, horizon=4):
        """Prevê vários símbolos numa chamada. Ver docstring do módulo."""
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
            reason = self._load_error or "CHRONOS_MODEL_UNAVAILABLE"
            for symbol, values in valid.items():
                results[symbol] = self._blocked(
                    symbol, reason, samples=len(values))
            return results

        symbols = list(valid.keys())
        try:
            medians = self._predict_medians(symbols, valid, horizon)
        except Exception as exc:
            print(f"[CHRONOS] Erro no batch: {exc}")
            for symbol in symbols:
                results[symbol] = self._blocked(
                    symbol, f"CHRONOS_FORECAST_FAILED:{type(exc).__name__}",
                    samples=len(valid[symbol]))
            return results

        for symbol in symbols:
            values = valid[symbol]
            last = float(values[-1])
            predicted = medians.get(symbol)
            if predicted is None or last <= 0:
                results[symbol] = self._blocked(
                    symbol, "CHRONOS_INVALID_FORECAST_VALUE",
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
                "source": "CHRONOS2_REAL",
                "variation_pct": round(float(variation_pct), 6),
                "forecast_variation_pct": round(float(variation_pct), 6),
                "volatility_pct": round(float(vol), 6) if vol else None,
                "threshold_pct": threshold,
                "horizon": horizon,
                "samples": len(values),
                "model": self.model_id,
                "role": "advisory_shadow",
                "read_only": True,
                "execution_allowed": False,
            }
        return results
