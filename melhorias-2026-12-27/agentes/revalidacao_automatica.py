#!/usr/bin/env python3
"""Agente de revalidação automática Sniper (criado 2026-12-25, pedido da Aline).

Roda em poll curto (hook sniper-revalidacao, 10s). Para cada sinal oficial
TERIA EMITIDO no ledger dos agentes cuja entrada exata está entre 20s e 75s
no futuro e que ainda não foi revalidado, busca candles M1 frescos no gateway
somente leitura e aplica a trava permanente da Aline:

  CANCELA só se momentum das 3 últimas fechadas CONTRA a direção
  E vela em formação sem corpo relevante a favor
  (corpo a favor < 50% do range mediano das ~20 fechadas, ou corpo contra).

Sem dado fresco / erro de gateway: NUNCA cancela (registra SEM_DADOS).
Toda revalidação é registrada com evidência (momentum, corpo em formação,
range mediano, razão sombra-momentum) em revalidacoes-ledger.md, cancele ou
não. Cancelamento grava a chave em cancelados.txt para o alerta nunca sair
como válido depois. Saída JSON na última linha: {"revalidacoes": [...]}.
Somente leitura: sem ordens, sem credenciais.
"""
import json
import os
import re
import sys
import urllib.request
from datetime import datetime
from statistics import median
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Sao_Paulo")
BASE = "/home/hatch/workspace/goals/sniper-v9-funcional/hidden_files"
LEDGER = f"{BASE}/agentes-sombra-ledger.md"
DONE = f"{BASE}/revalidacoes.txt"
CANCELLED = f"{BASE}/cancelados.txt"
RLEDGER = f"{BASE}/revalidacoes-ledger.md"
# Mesmo gateway somente leitura usado pelo vigia (vigia_sombra.py).
GATEWAY = os.environ.get(
    "SNIPER_GATEWAY_CANDLES",
    "http://100.105.35.66:8080/api/market/candles",
)
WINDOW_MIN_S = 20
WINDOW_MAX_S = 75

PATTERN = re.compile(
    r"\| (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) \|[^|]*\| (REAL|OTC) \| "
    r"([A-Z]{6}(?:-OTC)?) \| (CALL|PUT) \|[^|]*\| ([^|]+) \| ([\d.]+) \| "
    r"([\d.]+) \| ([^|]+) \| ([^|]+) \|.*formação (\d{2}:\d{2}) "
    r"entrada (\d{2}:\d{2}:\d{2}) fechamento (\d{2}:\d{2}:\d{2})"
)



def _gateway_open(req, timeout):
    """Gateway local no PC da Aline via Tailscale: proxy do runtime na porta 3130."""
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    if "//100." in GATEWAY and proxy:
        ts_proxy = proxy.rsplit(":", 1)[0] + ":3130"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": ts_proxy, "https": ts_proxy}))
        return opener.open(req, timeout=timeout)
    return _gateway_open(req, timeout=timeout)

def fetch(symbol, interval=60, count=40, timeout=8):
    url = f"{GATEWAY}?symbol={symbol}&interval={interval}&count={count}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "sniper-revalidacao/1.0"})
    with _gateway_open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out = []
    for c in data.get("candles") or []:
        try:
            out.append({
                "ts": float(c["timestamp"]), "open": float(c["open"]),
                "high": float(c["high"]), "low": float(c["low"]),
                "close": float(c["close"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda c: c["ts"])
    return out


def read_text(path):
    try:
        return open(path).read()
    except FileNotFoundError:
        return ""


def append(path, line):
    with open(path, "a") as fh:
        fh.write(line.rstrip("\n") + "\n")


def revalidate(sig, now):
    """Aplica a trava. Retorna dict com veredito e evidência."""
    direction = sig["direcao"]
    try:
        candles = fetch(sig["par"])
    except Exception as exc:  # erro de gateway nunca cancela
        return {**sig, "veredito": "SEM_DADOS",
                "motivo": f"erro no gateway ({type(exc).__name__}); sem cancelamento"}
    now_ts = now.timestamp()
    closed = [c for c in candles if c["ts"] + 60 <= now_ts + 2]
    forming = candles[-1] if candles and candles[-1]["ts"] + 60 > now_ts else None
    if len(closed) < 21:
        return {**sig, "veredito": "SEM_DADOS",
                "motivo": f"fechadas insuficientes ({len(closed)}); sem cancelamento"}
    age = now_ts - (closed[-1]["ts"] + 60)
    if age > 90:
        return {**sig, "veredito": "SEM_DADOS",
                "motivo": f"M1 velho ({age:.0f}s); sem cancelamento"}
    closes = [c["close"] for c in closed]
    mom3 = closes[-1] - closes[-4]
    mom_favor = mom3 != 0 and (mom3 > 0) == (direction == "CALL")
    med = median([c["high"] - c["low"] for c in closed[-20:]])
    if forming:
        fbody = forming["close"] - forming["open"]
        favor_body = abs(fbody) if (fbody > 0) == (direction == "CALL") and fbody != 0 else 0.0
    else:
        fbody, favor_body = None, 0.0
    ratio = abs(mom3) / med if med else None
    cancel = (not mom_favor) and favor_body < 0.5 * med
    return {
        **sig,
        "veredito": "CANCELA" if cancel else "MANTERIA",
        "momentum_3": mom3,
        "momentum_a_favor": mom_favor,
        "corpo_formacao": fbody,
        "corpo_a_favor": favor_body,
        "range_mediano": med,
        "razao_sombra_momentum": round(ratio, 2) if ratio is not None else None,
        "sombra_momentum": (
            None if ratio is None else
            "passaria" if ratio < 2.0 else "barraria"),
        "idade_m1_s": round(age),
    }


def main():
    now = datetime.now(TZ)
    if "--now" in sys.argv:  # teste manual: --now "2026-12-25 19:06:45"
        now = datetime.strptime(
            sys.argv[sys.argv.index("--now") + 1],
            "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    dry = "--dry" in sys.argv
    done = read_text(DONE)
    results = []
    for line in read_text(LEDGER).splitlines()[-40:]:
        if "TERIA EMITIDO" not in line:
            continue
        m = PATTERN.search(line)
        if not m:
            continue
        (date, confirmed, market, pair, direction, votes, prob, score,
         ema, via, formation, entry_t, close_t) = [g.strip() for g in m.groups()]
        entry = datetime.strptime(
            f"{date} {entry_t}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        secs = (entry - now).total_seconds()
        key = f"{date} {pair} {direction} {entry_t}"
        if key in done or not (WINDOW_MIN_S <= secs <= WINDOW_MAX_S):
            continue
        sig = {"chave": key, "par": pair, "direcao": direction,
               "mercado": market, "score": score, "votos": votes,
               "prob_up": prob, "ema": ema, "via": via,
               "formacao": formation, "entrada": entry_t,
               "fechamento": close_t, "segundos_para_entrada": int(secs),
               "confirmado_as": confirmed}
        result = revalidate(sig, now)
        result["revalidado_as"] = now.strftime("%Y-%m-%d %H:%M:%S")
        # SEM_DADOS com folga (>30s p/ entrada): não fecha a revalidação,
        # tenta de novo no próximo poll (gateway é intermitente). Só registra
        # o desfecho final, para a evidência não virar spam nem fingir trava.
        if result["veredito"] == "SEM_DADOS" and secs > 30:
            continue
        results.append(result)
        if not dry:
            append(DONE, f"{key} {result['veredito']} {result['revalidado_as']}")
            if result["veredito"] == "CANCELA":
                append(CANCELLED, key)
            append(RLEDGER, "- " + json.dumps(result, ensure_ascii=False))
    print(json.dumps({"revalidacoes": results}, ensure_ascii=False))


if __name__ == "__main__":
    main()
