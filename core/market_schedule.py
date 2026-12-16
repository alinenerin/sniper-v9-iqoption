"""Decisão de mercado por horário (regra da Aline, somente leitura).

OTC: segunda a sexta a partir das 16:00 America/Sao_Paulo e sábado/domingo
o dia todo. Nos demais horários, mercado real (unified: binárias + Forex).
Função pura e testável: não faz I/O, não aprova sinal, não executa ordem.
"""
from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

SAO_PAULO = ZoneInfo("America/Sao_Paulo")
OTC_WEEKDAY_START = time(16, 0)


def _local(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(SAO_PAULO)
    if moment.tzinfo is None:
        # Naive é interpretado como horário local de São Paulo.
        return moment.replace(tzinfo=SAO_PAULO)
    return moment.astimezone(SAO_PAULO)


def market_for_datetime(moment: datetime | None = None) -> dict:
    """Retorna a decisão de mercado para o instante dado.

    ``market`` é ``"otc"`` ou ``"unified"``; ``otc_only`` espelha o input do
    workflow unified para o roteador /scan usar sem recalcular a regra.
    """
    local = _local(moment)
    weekend = local.weekday() >= 5
    otc = weekend or local.time() >= OTC_WEEKDAY_START
    if weekend:
        reason = "WEEKEND_OTC_ALL_DAY"
    elif otc:
        reason = "WEEKDAY_FROM_16H_OTC"
    else:
        reason = "WEEKDAY_BEFORE_16H_REAL"
    return {
        "market": "otc" if otc else "unified",
        "otc_only": otc,
        "include_otc": False,
        "reason": reason,
        "local_time": local.isoformat(),
        "timezone": "America/Sao_Paulo",
        "read_only": True,
        "execution_allowed": False,
    }


def is_otc_time(moment: datetime | None = None) -> bool:
    return bool(market_for_datetime(moment)["otc_only"])
