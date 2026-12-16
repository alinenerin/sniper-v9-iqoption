"""Comparação em sombra FinBERT atual × alternativo MIT (funções puras).

O modelo principal (ProsusAI/finbert) continua decidindo como hoje; o
alternativo (arsentev-ai/finbert-alternative-financial-sentiment, MIT)
só é registrado para medir concordância antes de qualquer troca.
Nenhuma função aqui carrega modelo nem acessa rede.
"""
from __future__ import annotations

SHADOW_MODEL = "arsentev-ai/finbert-alternative-financial-sentiment"
PRIMARY_MODEL = "ProsusAI/finbert"


def _norm_label(value) -> str:
    return str(value or "").strip().lower()


def compare_shadow(primary_labels, shadow_labels):
    """Compara labels primários e sombra manchete a manchete.

    primary_labels/shadow_labels: listas de dicts {label, score, text}
    alinhadas por posição (mesmas manchetes, mesma ordem). Retorna dict
    serializável com concordância por manchete e taxa geral. Listas
    vazias/ausentes => status unavailable, sem exceção.
    """
    primary = list(primary_labels or [])
    shadow = list(shadow_labels or [])
    if not primary or not shadow:
        return {
            "shadow_status": "unavailable",
            "shadow_model": SHADOW_MODEL,
            "reason": "NO_LABELS_TO_COMPARE",
            "compared": 0,
            "agreements": 0,
            "agreement_rate": None,
            "headlines": [],
            "read_only": True,
            "execution_allowed": False,
        }
    headlines = []
    agreements = 0
    for primary_item, shadow_item in zip(primary, shadow):
        primary_label = _norm_label(primary_item.get("label"))
        shadow_label = _norm_label(shadow_item.get("label"))
        agree = bool(primary_label) and primary_label == shadow_label
        agreements += 1 if agree else 0
        headlines.append({
            "text": primary_item.get("text"),
            "primary_label": primary_label or None,
            "primary_score": primary_item.get("score"),
            "shadow_label": shadow_label or None,
            "shadow_score": shadow_item.get("score"),
            "agree": agree,
        })
    compared = len(headlines)
    return {
        "shadow_status": "ok",
        "shadow_model": SHADOW_MODEL,
        "primary_model": PRIMARY_MODEL,
        "compared": compared,
        "agreements": agreements,
        "agreement_rate": round(agreements / compared, 6) if compared else None,
        "headlines": headlines,
        "read_only": True,
        "execution_allowed": False,
    }


def shadow_unavailable(reason):
    """Bloco padrão quando o modelo sombra não carrega/responde."""
    return {
        "shadow_status": "unavailable",
        "shadow_model": SHADOW_MODEL,
        "reason": str(reason),
        "compared": 0,
        "agreements": 0,
        "agreement_rate": None,
        "headlines": [],
        "read_only": True,
        "execution_allowed": False,
    }
