#!/usr/bin/env python3
"""Agentes locais de confirmação Sniper — MODO SOMBRA (Aline, 2026-12-19).

Replica localmente a confirmação que hoje roda no scan do GitHub (~5min):
votos SMC / XGBoost / M5, score fundido + bônus de consenso, veto de
inconsistência, gate OTC (via forte / meio-termo) e classificação de
revalidação. Lê candidatos fortes (>=90) novos do ledger do vigia,
confirma em segundos e registra em ledger sombra próprio. NUNCA alerta
sinal oficial, nunca ordens, somente leitura, sem secrets.

Fidelidade ao repo alinenerin/sniper-v9-iqoption (main c/ PR #71):
- SMC: core.smc_analysis.SMCAnalysis.get_smc_score (importado do repo)
- Veto: core.inconsistency_veto.evaluate_inconsistency_veto (importado)
- Consenso: core.direction_aggregator.aggregate_direction (importado;
  quórum >=2 votos, zero oposição; XGBoost vota fora de 0.45-0.55)
- XGBoost: mesmo treino do scan (scripts/train_xgboost_inference.py):
  features ret1/range/body/volatility/ema_fast_gap/ema_slow_gap, alvo
  próximo fechamento, XGBClassifier(150, depth4, lr.05), treinado no
  snapshot dos 10 pares do mercado vigente a cada confirmação.
- M5: _native_m5_bias do scan (EMA9 vs EMA21 + inclinação 3 velas,
  fechamento vs EMA21) + BinaryPolicy.m5_confirmation equivalente.
- Score: fusão technical_core .35 / smc .20 / vsa .15 / xgboost .10
  (ai_ensemble .20 x .5), renormalizada sem componentes ausentes;
  bônus consenso +5 (2 votos) / +10 (3 votos); mínimo oficial 75.
Diferenças honestas vs scan: sem TimesFM/FinBERT/Darts/sentimento
(consultivos no scan; sentimento excluído e renormalizado, como quando
bloqueado no scan), sem timing final/payout (consultivo desde PR #71).
"""
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Sao_Paulo")
BASE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("SNIPER_REPO", os.path.expanduser("~/workspace/projects/sniper-payout-fix"))
sys.path.insert(0, REPO)

GATEWAY = "http://100.105.35.66:8080/api/market/candles"
PAIRS = ["EURUSD", "EURGBP", "GBPJPY", "EURJPY", "GBPUSD",
         "USDJPY", "NZDUSD", "USDCHF", "AUDUSD", "USDCAD"]
VIGIA_LEDGER = os.path.join(BASE, "..", "vigia-sombra-ledger.md")
VIGIA_STATE = os.path.join(BASE, "..", "vigia", "vigia-state.json")
LEDGER = os.path.join(BASE, "..", "agentes-sombra-ledger.md")
STATE = os.path.join(BASE, "agentes-state.json")
LOG = os.path.join(BASE, "agentes.log")
MIN_SCORE = 90.0
COOLDOWN_S = 300          # por par/direção, para medir sem loop
FRESH = timedelta(seconds=120)
FEATURES = ['ret1', 'range', 'body', 'volatility', 'ema_fast_gap', 'ema_slow_gap']


def now_sp():
    return datetime.now(TZ)


def log(msg):
    line = f"{now_sp():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass



def _gateway_open(req, timeout):
    """Gateway local no PC da Aline via Tailscale: proxy do runtime na porta 3130."""
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    if "//100." in GATEWAY and proxy:
        ts_proxy = proxy.rsplit(":", 1)[0] + ":3130"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": ts_proxy, "https": ts_proxy}))
        return opener.open(req, timeout=timeout)
    return _gateway_open(req, timeout=timeout)

def fetch(symbol, interval, count, timeout=12, retries=1):
    url = f"{GATEWAY}?symbol={symbol}&interval={interval}&count={count}"
    req = urllib.request.Request(url, headers={"User-Agent": "sniper-agentes-sombra/1.0"})
    last_exc = None
    for _ in range(retries):
        try:
            with _gateway_open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as exc:
            last_exc = exc
    else:
        raise last_exc
    out = []
    for c in data.get("candles") or []:
        try:
            out.append({"timestamp": float(c["timestamp"]), "open": float(c["open"]),
                        "high": float(c["high"]), "low": float(c["low"]),
                        "close": float(c["close"]),
                        "volume": float(c.get("volume") or 0)})
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda c: c["timestamp"])
    return out


def closed(candles, interval, now_ts):
    return [c for c in candles if c["timestamp"] + interval <= now_ts + 2]


def vigia_cache():
    """Candles que o vigia já coletou (19/12): confirmar reaproveitando,
    sem pedir os 10 pares de novo a um gateway lento. Retorna
    {symbol: {"fetched_at": ts, "m1": [...], "m5": [...]}} no formato
    dos agentes (timestamp/volume)."""
    try:
        data = json.load(open(VIGIA_STATE, encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for sym, entry in (data.get("candles") or {}).items():
        conv = {}
        for key in ("m1", "m5"):
            conv[key] = [{"timestamp": float(c["ts"]), "open": float(c["open"]),
                          "high": float(c["high"]), "low": float(c["low"]),
                          "close": float(c["close"]), "volume": 0.0}
                         for c in (entry.get(key) or [])
                         if isinstance(c, dict) and "ts" in c]
        out[sym] = {"fetched_at": float(entry.get("fetched_at") or 0), **conv}
    # M5 cacheado antigo do vigia também serve se ainda não houver novo.
    for sym, (ts, candles) in (data.get("m5") or {}).items():
        if sym not in out:
            out[sym] = {"fetched_at": float(ts), "m1": [],
                        "m5": [{"timestamp": float(c["ts"]),
                                "open": float(c["open"]), "high": float(c["high"]),
                                "low": float(c["low"]), "close": float(c["close"]),
                                "volume": 0.0} for c in candles
                               if isinstance(c, dict) and "ts" in c]}
    return out


def ema_series(values, span):
    k = 2.0 / (span + 1)
    out, val = [], None
    for v in values:
        val = v if val is None else v * k + val * (1 - k)
        out.append(val)
    return out


def technical_core(direction, closes):
    """Réplica de SupremeIntelligence._calculate_technical_core."""
    if len(closes) < 21:
        return 50.0
    lookback = min(21, len(closes) - 1)
    base, last = closes[-1 - lookback], closes[-1]
    momentum = last - base
    if abs(momentum) <= max(abs(base) * 1e-8, 1e-12):
        return 50.0
    strength = min(50.0, abs(momentum) / max(abs(base), 1e-12) * 10000.0)
    if strength < 5.0:
        strength = 25.0
    aligned = (momentum > 0) == (direction == "CALL")
    return round(max(0.0, min(100.0, 50.0 + strength if aligned else 50.0 - strength)), 4)


def vsa_score(m1):
    """Réplica enxuta de core.vsa_analysis (range/volume relativos)."""
    try:
        import pandas as pd
        from core.vsa_analysis import VSAAnalysis
        df = pd.DataFrame(m1)
        score, details = VSAAnalysis.calculate_vsa(df)
        return float(score), bool(details.get("anomaly", False))
    except Exception:
        return 50.0, False


def m5_bias(m5_closed):
    """Réplica de _native_m5_bias (scan)."""
    closes = [c["close"] for c in m5_closed]
    if len(closes) < 25:
        return None, "M5_INSUFFICIENT_CLOSES"
    fast = ema_series(closes, 9)
    slow = ema_series(closes, 21)
    slope = fast[-1] - fast[-4]
    if fast[-1] > slow[-1] and closes[-1] > slow[-1] and slope > 0:
        return "CALL", "M5_BIAS_EMA9_EMA21_SLOPE"
    if fast[-1] < slow[-1] and closes[-1] < slow[-1] and slope < 0:
        return "PUT", "M5_BIAS_EMA9_EMA21_SLOPE"
    return None, "M5_BIAS_NEUTRAL"


def xgboost_probability(snapshot, symbol):
    """Mesmo treino/inferência do scan; retorna prob. de alta ou None."""
    import numpy as np
    import pandas as pd
    from xgboost import XGBClassifier
    rows_all = []
    for sym, candles in snapshot.items():
        if len(candles) < 60:
            continue
        df = pd.DataFrame(candles)
        close, high, low, op = df['close'], df['high'], df['low'], df['open']
        f = pd.DataFrame(index=df.index)
        f['ret1'] = close.pct_change()
        f['range'] = (high - low) / close
        f['body'] = (close - op) / op
        f['volatility'] = close.pct_change().rolling(20).std()
        f['ema_fast_gap'] = close / close.ewm(span=9).mean() - 1
        f['ema_slow_gap'] = close / close.ewm(span=50).mean() - 1
        f['target'] = (close.shift(-1) > close).astype(int)
        rows_all.append(f.dropna())
    if not rows_all:
        return None, "XGBOOST_NO_CANDLE_TRAINING_DATA"
    data = pd.concat(rows_all).reset_index(drop=True)
    if data['target'].nunique() < 2:
        return None, "XGBOOST_SINGLE_CLASS_LABELS"
    split = int(len(data) * 0.8)
    model = XGBClassifier(n_estimators=150, max_depth=4, learning_rate=.05,
                          subsample=.9, colsample_bytree=.9,
                          objective='binary:logistic', eval_metric='logloss',
                          random_state=42)
    model.fit(data[FEATURES].iloc[:split], data['target'].iloc[:split])
    candles = snapshot.get(symbol) or []
    if len(candles) < 60:
        return None, "INSUFFICIENT_CANDLES"
    df = pd.DataFrame(candles)
    close, high, low, op = df['close'], df['high'], df['low'], df['open']
    z = pd.DataFrame({'ret1': close.pct_change(), 'range': (high - low) / close,
                      'body': (close - op) / op,
                      'volatility': close.pct_change().rolling(20).std(),
                      'ema_fast_gap': close / close.ewm(span=9).mean() - 1,
                      'ema_slow_gap': close / close.ewm(span=50).mean() - 1}
                     ).dropna().iloc[-1:][FEATURES]
    return float(model.predict_proba(z)[0, 1]), "inference_ok"


def confirm(cand):
    """Confirmação local completa de um candidato do vigia (sombra)."""
    import pandas as pd
    from core.smc_analysis import SMCAnalysis
    from core.inconsistency_veto import evaluate_inconsistency_veto
    from core.direction_aggregator import aggregate_direction

    t0 = time.monotonic()
    symbol, direction, market = cand["par"], cand["direcao"], cand["mercado"]
    suffix = "-OTC" if market == "OTC" else ""
    symbols = [p + suffix for p in PAIRS]
    now_ts = time.time()
    # 1) Reaproveita os candles do vigia (frescos o bastante); só busca
    # no gateway o que faltar/estiver velho, com timeout curto e sem
    # retry — era isso que fazia a confirmação levar ~2min e voltar vazia.
    cache = vigia_cache()
    snapshot, from_cache = {}, 0
    for sym in symbols:
        entry = cache.get(sym) or {}
        m1c = closed(entry.get("m1") or [], 60, now_ts)
        fresh_enough = (now_ts - entry.get("fetched_at", 0) <= 240
                        and m1c and now_ts - m1c[-1]["timestamp"] <= 300)
        if len(m1c) >= 55 and fresh_enough:
            snapshot[sym] = m1c
            from_cache += 1
    missing = [s for s in symbols if s not in snapshot]
    if missing:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = {pool.submit(fetch, s, 60, 150): s for s in missing}
            for fut, sym in futs.items():
                try:
                    snapshot[sym] = closed(fut.result(timeout=20), 60, now_ts)
                except Exception:
                    snapshot[sym] = []
    m1 = snapshot.get(symbol) or []
    entry = cache.get(symbol) or {}
    m5 = closed(entry.get("m5") or [], 300, now_ts)
    if len(m5) < 25 or (m5 and now_ts - m5[-1]["timestamp"] > 900):
        try:
            m5 = closed(fetch(symbol, 300, 60), 300, now_ts)
        except Exception:
            pass  # mantém o M5 do cache, mesmo velho, p/ registrar o motivo
    if len(m1) < 55:
        return {**cand, "resultado": "SEM_DADOS",
                "motivo": f"M1 insuficientes ({len(m1)}); cache do vigia {from_cache}/10",
                "latencia_s": round(time.monotonic() - t0, 1)}

    df = pd.DataFrame(m1 + [dict(m1[-1])])  # SMC descarta a última (formação)
    smc_score, smc_details = SMCAnalysis.get_smc_score(df)
    prob, xgb_status = xgboost_probability(snapshot, symbol)
    xgb_ev = ({"status": "inference_ok", "probability_up": prob}
              if prob is not None else {"status": "blocked", "reason": xgb_status})
    bias, bias_reason = m5_bias(m5)
    m5_ev = {"status": "inference_ok", "m5_vote": bias, "vote_reason": bias_reason}
    agg = aggregate_direction(smc=smc_details, xgboost=xgb_ev, m5_engine=m5_ev)
    votes = agg["votes"]
    confirmed_dir = agg["direction_confirmed"]

    closes = [c["close"] for c in m1]
    smc_dir = str(smc_details.get("score_direction") or "NEUTRAL").upper()
    core_dir = smc_dir if smc_dir in ("CALL", "PUT") else direction
    vsa, vsa_anomaly = vsa_score(m1)
    parts = [("technical_core", technical_core(core_dir, closes), 0.35),
             ("smc", float(smc_score), 0.20), ("vsa", vsa, 0.15)]
    if prob is not None:
        p = prob * 100.0
        parts.append(("xgboost", p if direction == "CALL" else 100.0 - p, 0.10))
    fused = sum(v * w for _, v, w in parts) / sum(w for _, _, w in parts)
    directional = [votes.get(n) for n in ("smc", "xgboost", "m5_engine")
                   if votes.get(n) in ("CALL", "PUT")]
    bonus = 0
    if confirmed_dir in ("CALL", "PUT") and directional and all(v == confirmed_dir for v in directional):
        bonus = 5 if len(directional) == 2 else 10 if len(directional) == 3 else 0
    score = round(min(100.0, fused + bonus), 1)
    if vsa_anomaly:
        score = 0.0

    veto = evaluate_inconsistency_veto(m1, direction)
    # EMA cascade M1 (gate OTC)
    emas = {p: ema_series(closes, p)[-1] for p in (7, 9, 21, 50)}
    aligned = sum(1 for v in emas.values()
                  if (closes[-1] > v) == (direction == "CALL") and closes[-1] != v)
    mom3 = closes[-1] - closes[-4]
    mom_favor = mom3 != 0 and (mom3 > 0) == (direction == "CALL")
    last = m1[-1]
    body = abs(last["close"] - last["open"])
    rng = last["high"] - last["low"]
    med = median([c["high"] - c["low"] for c in m1[-20:]]) or rng
    candle_dir = "CALL" if last["close"] > last["open"] else "PUT" if last["close"] < last["open"] else None
    contrary_marubozu = bool(rng > 0 and body >= 0.9 * rng and body >= 0.5 * med
                             and candle_dir and candle_dir != direction)
    unanimous = len(directional) == 3 and all(v == direction for v in directional)
    via = None
    if market == "OTC":
        if unanimous and aligned == 4:
            via = "FORTE"
        elif aligned >= 3 and mom_favor and not contrary_marubozu:
            via = "MEIO-TERMO"

    # Classificação de revalidação (estado atual, sem esperar entrada)
    forming = None
    try:
        raw = fetch(symbol, 60, 3, timeout=8)
    except Exception:
        raw = []
    if raw and raw[-1]["timestamp"] + 60 > now_ts:
        forming = raw[-1]
    reval = "sem formação"
    if forming:
        fbody = forming["close"] - forming["open"]
        favor_body = abs(fbody) if (fbody > 0) == (direction == "CALL") else 0.0
        if not mom_favor and favor_body < 0.5 * med:
            reval = "CANCELARIA"
        else:
            reval = "manteria"

    motivos = []
    if confirmed_dir != direction:
        motivos.append(f"consenso {agg['direction_reason']}")
    if score < 75:
        motivos.append(f"score {score} < 75")
    if bias != direction:
        motivos.append(f"M5 não confirma ({bias_reason})")
    if veto.get("vetoed"):
        motivos.append("VETO inconsistência")
    if vsa_anomaly:
        motivos.append("VSA exaustão")
    if market == "OTC" and not via:
        motivos.append(f"gate OTC (EMA {aligned}/4, mom {'a favor' if mom_favor else 'contra'}"
                       f"{', marubozu contrário' if contrary_marubozu else ''})")
    # Filtro estrito em SOMBRA (revisão pedida pela Aline 2026-12-24):
    # não altera o oficial; só classifica se passaria no corte apertado
    # (unânime + score>=85 + momentum a favor + EMA 4/4) p/ medir placar.
    estrito_ok = bool(unanimous and score >= 85 and mom_favor and aligned == 4)
    estrito_motivos = []
    if not unanimous:
        estrito_motivos.append("não-unânime")
    if score < 85:
        estrito_motivos.append(f"score {score}<85")
    if not mom_favor:
        estrito_motivos.append("momentum contra")
    if aligned != 4:
        estrito_motivos.append(f"EMA {aligned}/4")
    # Variantes em sombra p/ achar filtro que mantém wins (Aline 2026-12-24):
    # B=score>=82 | C=score>=78+momentum a favor+EMA4/4 | D=só unânime.
    xgb_alinhado = None if prob is None else (prob if direction == "CALL" else 1.0 - prob)
    sombra_variantes = (f"B:{'PASSA' if score >= 82 else 'BARRA'} "
                        f"C:{'PASSA' if score >= 78 and mom_favor and aligned == 4 else 'BARRA'} "
                        f"D:{'PASSA' if unanimous else 'BARRA'} "
                        f"E:{'PASSA' if xgb_alinhado is None or xgb_alinhado < 0.75 else 'BARRA'}")
    # Trava E OFICIAL (ativada pela Aline 2026-12-27): confiança XGBoost
    # alinhada >=75% barra o sinal (movimento esticado/exaurido).
    # Sem prob nunca barra. Sombra desde 24/12: evitou 4 losses, 0 win barrado.
    if xgb_alinhado is not None and xgb_alinhado >= 0.75:
        motivos.append(f"TRAVA E (XGBoost alinhado {xgb_alinhado*100:.1f}% >= 75%)")
    # Zona do gráfico + regime em SOMBRA (pedido Aline 27/12): classifica
    # sem barrar, p/ medir se zona vermelha separa win de loss.
    _win = m1[-60:] if len(m1) >= 20 else m1
    _hi = max(c["high"] for c in _win); _lo = min(c["low"] for c in _win)
    _pos = (closes[-1] - _lo) / (_hi - _lo) if _hi > _lo else 0.5
    if direction == "PUT":
        _zona = "AZUL" if _pos >= 2/3 else "VERMELHA" if _pos <= 1/3 else "AMARELA"
        _dist_bps = (closes[-1] - _lo) / closes[-1] * 10000 if closes[-1] else 0
    else:
        _zona = "AZUL" if _pos <= 1/3 else "VERMELHA" if _pos >= 2/3 else "AMARELA"
        _dist_bps = (_hi - closes[-1]) / closes[-1] * 10000 if closes[-1] else 0
    _med_bps = med / closes[-1] * 10000 if closes[-1] else 0
    _regime = "BAIXA" if _med_bps < 1.5 else "ALTA" if _med_bps > 4 else "NORMAL"
    sombra_zona = f"zona:{_zona} pos{round(_pos*100)}% dist{_dist_bps:.2f}bps regime:{_regime}"
    # Cooldown mesmo par+direção em SOMBRA (pedido Aline 27/12): sinal
    # repetido em <20min persegue o mesmo movimento; medir sem barrar.
    _cool = "livre"
    try:
        for _ln in open(LEDGER, encoding="utf-8").read().splitlines()[-60:]:
            if "TERIA EMITIDO" in _ln and f"| {symbol} | {direction} |" in _ln:
                _ts = _ln.split("|")[1].strip()
                _dt = datetime.strptime(_ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
                _age = (datetime.fromtimestamp(now_ts, TZ) - _dt).total_seconds() / 60
                if 0 <= _age < 20:
                    _cool = f"repetido{_age:.0f}min"
    except Exception:
        pass
    sombra_zona += f" cooldown:{_cool}"
    # Time M1 x M3 em SOMBRA (pedido Aline 27/12): cenário decide a
    # expiração recomendada; auditoria compara teria-M1 x M3 oficial.
    _mom_ratio = abs(mom3) / med if med else 0
    # Saída avaliada pelo momento (Aline 27/12): M1-curto = próximo
    # minuto cheio (pode durar <60s), M1-60 = entrada+60s, M3 oficial.
    _time_rec = "M1" if (_dist_bps < 2 or _regime == "BAIXA" or _mom_ratio >= 2) else "M3"
    if _time_rec == "M1" and _mom_ratio >= 2:
        _time_rec = "M1-curto"
    # Time do sistema (decisão Aline 27/12 18:33: NÃO existe time oficial
    # fixo; o sistema diz o time de cada sinal pelo cenário). v2 nasceu do
    # EURUSD-OTC 13:16:40 — PUT encostado no suporte (pos10%), repetido em
    # 14min, regime ALTA; M3 LOSS 52, M1-curto (20s) teria WIN 14. O alerta
    # mostra entrada e saída em segundo exato + motivo; a auditoria mede o
    # resultado principal na saída mandada e as demais como aprendizado.
    _extremo = (_pos <= 0.15) if direction == "PUT" else (_pos >= 0.85)
    _repetido = _cool.startswith("repetido")
    if _extremo or (_repetido and _regime == "ALTA") or _mom_ratio >= 2:
        _time_rec2 = "M1-curto"
    elif _dist_bps < 2 or _regime == "BAIXA":
        _time_rec2 = "M1"
    else:
        _time_rec2 = "M3"
    sombra_zona += f" time-rec:{_time_rec} time-rec2:{_time_rec2} momratio{_mom_ratio:.2f}"
    # Alinhamento total em SOMBRA (Aline 27/12 18:40: "emitir sinal somente
    # quando tudo se alinha"): classifica sem barrar ainda, p/ medir o que a
    # trava barraria antes de virar oficial. Desalinhado = encostado na
    # barreira (extremo no range) perseguindo movimento repetido <20min —
    # casos 13:16 (M3 LOSS) e 15:10 (LOSS em toda saída) de 27/12.
    _alinhado = not (_extremo and _repetido)
    sombra_zona += f" alinhamento:{'ALINHADO' if _alinhado else 'DESALINHADO-extremo+repetido'}"
    resultado = "TERIA EMITIDO" if not motivos else "BARRADO"
    timing = {}
    if resultado == "TERIA EMITIDO":
        # Timing oficial (promoção autorizada pela Aline 2026-12-23):
        # segundo exato calculado da evidência, lead >=150s, M3.
        try:
            from engines.binary.sniper_timing import plan_official_entry
            stream_age = max(0.0, now_ts - (m1[-1]["timestamp"] + 60))
            plan = plan_official_entry(epoch=now_ts, direction=direction,
                                       score=score, momentum_aligned=mom_favor,
                                       stream_age_seconds=stream_age)
            if plan.get("valid"):
                timing = {"formacao": plan["formation_at_brt"],
                          "entrada": plan["execution_sniper_at"],
                          "fechamento": plan["expiry_at_brt"],
                          "lead_s": plan["lead_time_seconds"]}
        except Exception:
            timing = {}
    return {**cand, **timing, "votos": f"{votes.get('smc') or '—'}/{votes.get('xgboost') or '—'}/{votes.get('m5_engine') or '—'}",
            "xgb_prob": round(prob, 4) if prob is not None else None,
            "score_local": score, "ema": f"{aligned}/4", "via": via or "—",
            "veto": "SIM" if veto.get("vetoed") else "não", "reval": reval,
            "resultado": resultado,
            "motivo": ("; ".join(motivos) or "passou em tudo")
                      + (" [sombra-estrito: PASSA]" if estrito_ok
                         else f" [sombra-estrito: BARRA {', '.join(estrito_motivos)}]")
                      + f" [sombra-variantes {sombra_variantes}] [sombra-{sombra_zona}]"
                      + (f" [formação {timing['formacao']} entrada {timing['entrada']} "
                         f"fechamento {timing['fechamento']}]" if timing else "")
                      + f" [candles: cache vigia {from_cache}/10]",
            "latencia_s": round(time.monotonic() - t0, 1)}


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return None


def save_state(st):
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"))
    os.replace(tmp, STATE)


def ledger_add(r):
    header = not os.path.exists(LEDGER)
    with open(LEDGER, "a", encoding="utf-8") as fh:
        if header:
            fh.write("# Agentes locais Sniper — ledger SOMBRA (confirmação local, NÃO são sinais oficiais)\n\n")
            fh.write("| Confirmado em (SP) | Candidato vigia | Mercado | Par | Direção | Score rápido | Votos SMC/XGB/M5 | Prob XGB | Score local | EMA | Via OTC | Veto | Revalidação | Resultado sombra | Motivo | Latência |\n")
            fh.write("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n")
        fh.write(f"| {now_sp():%Y-%m-%d %H:%M:%S} | {r['capturado']} | {r['mercado']} | {r['par']} "
                 f"| {r['direcao']} | {r['score_rapido']} | {r.get('votos','—')} "
                 f"| {r.get('xgb_prob') if r.get('xgb_prob') is not None else '—'} "
                 f"| {r.get('score_local','—')} | {r.get('ema','—')} | {r.get('via','—')} "
                 f"| {r.get('veto','—')} | {r.get('reval','—')} | {r['resultado']} "
                 f"| {r['motivo']} | {r['latencia_s']}s |\n")


def main():
    st = load_state()
    now = now_sp()
    if st is None:
        save_state({"watermark": now.isoformat(), "cooldowns": {}})
        log("agentes-sombra estado inicializado")
        print(json.dumps({"confirmados": 0, "reason": "estado inicializado"}))
        return 0
    wm = datetime.fromisoformat(st["watermark"])
    cands = []
    try:
        lines = open(VIGIA_LEDGER).read().splitlines()
    except OSError:
        lines = []
    for ln in lines:
        m = re.match(r"\|\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*\|\s*(\w+)\s*\|\s*([\w-]+)\s*\|\s*(CALL|PUT)\s*\|\s*([\d.]+)\s*\|", ln)
        if not m:
            continue
        ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        if ts > wm and now - ts <= FRESH and float(m.group(5)) >= MIN_SCORE:
            cands.append({"ts": ts, "capturado": m.group(1), "mercado": m.group(2),
                          "par": m.group(3), "direcao": m.group(4),
                          "score_rapido": float(m.group(5))})
    if cands:
        st["watermark"] = max(c["ts"] for c in cands).isoformat()
    done = []
    for cand in sorted(cands, key=lambda x: -x["score_rapido"])[:2]:
        key = f"{cand['par']}:{cand['direcao']}"
        cd = st["cooldowns"].get(key)
        if cd and (now - datetime.fromisoformat(cd)).total_seconds() < COOLDOWN_S:
            continue
        st["cooldowns"][key] = now.isoformat()
        try:
            r = confirm(cand)
        except Exception as exc:
            r = {**cand, "resultado": "ERRO", "motivo": type(exc).__name__, "latencia_s": 0}
        ledger_add(r)
        log(f"CONFIRMAÇÃO SOMBRA {r['par']} {r['direcao']} votos={r.get('votos')} "
            f"score_local={r.get('score_local')} {r['resultado']} ({r['motivo']}) "
            f"latencia={r['latencia_s']}s")
        done.append(r)
    save_state(st)
    sinais = [{k: r.get(k) for k in ("par", "direcao", "mercado", "score_local",
                                      "votos", "via", "formacao", "entrada",
                                      "fechamento", "lead_s", "capturado")}
              for r in done if r.get("resultado") == "TERIA EMITIDO" and r.get("entrada")]
    print(json.dumps({"confirmados": len(done),
                      "pares": [r["par"] for r in done],
                      "sinais": sinais}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
