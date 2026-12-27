#!/usr/bin/env python3
"""Agentes extras Sniper (pedido da Aline, 2026-12-25 noite).

Três agentes, todos somente leitura, nenhum altera o oficial sozinho:

  risco   — vigia o dia como um todo (sinais entregues, placar, losses
            seguidos) e avisa em sombra ao cruzar limiares de proteção.
            Não bloqueia sinal: quem decide parar é a Aline.
  regime  — classifica cada sinal oficial pelo regime de volatilidade
            (range mediano M1 em bps) e registra em sombra, para medir se
            mercado parado explica loss por margem pequena. Não barra nada.
  saude   — vigia a saúde do dado (último ciclo fresco do vigia) e avisa
            só na transição fresco<->morto, sem spam. Failover para o
            gateway local entra amanhã via SNIPER_GATEWAY_CANDLES.

Uso: agentes_extras.py risco|regime|saude [--dry]
Saída JSON na última linha.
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
GATEWAY = os.environ.get(
    "SNIPER_GATEWAY_CANDLES",
    "http://100.105.35.66:8080/api/market/candles",
)
PATTERN = re.compile(
    r"\| (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) \|[^|]*\| (REAL|OTC) \| "
    r"([A-Z]{6}(?:-OTC)?) \| (CALL|PUT) \|[^|]*\| ([^|]+) \| ([\d.]+) \| "
    r"([\d.]+) \| ([^|]+) \| ([^|]+) \|.*formação (\d{2}:\d{2}) "
    r"entrada (\d{2}:\d{2}:\d{2}) fechamento (\d{2}:\d{2}:\d{2})"
)


def read_text(path):
    try:
        return open(path).read()
    except FileNotFoundError:
        return ""


def append(path, line):
    with open(path, "a") as fh:
        fh.write(line.rstrip("\n") + "\n")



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
        url, headers={"User-Agent": "sniper-agentes-extras/1.0"})
    with _gateway_open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out = []
    for c in data.get("candles") or []:
        try:
            out.append({"ts": float(c["timestamp"]), "open": float(c["open"]),
                        "high": float(c["high"]), "low": float(c["low"]),
                        "close": float(c["close"])})
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda c: c["ts"])
    return out


# ---------------------------------------------------------------- risco
def risco(now, dry):
    today = now.strftime("%Y-%m-%d")
    delivered = [ln for ln in read_text(f"{BASE}/alertas-entregues.txt").splitlines()
                 if ln.startswith(today)]
    audit = read_text(f"{BASE}/assertividade-ledger.md")
    # Placar principal do dia: última menção "principal executável conclusivos XW-YL"
    wins = losses = None
    for m in re.finditer(r"principal executável conclusivos (\d+)W-(\d+)L", audit):
        wins, losses = int(m.group(1)), int(m.group(2))
    # Losses seguidos: resultados oficiais entregues de hoje, em ordem
    results = []
    for m in re.finditer(
            r"## " + today + r" \d{2}:\d{2}:\d{2} [A-Z]{6}(?:-OTC)? (?:CALL|PUT)"
            r" — OFICIAL agentes locais( \(EXPIRADO[^\n]*)?\n- .*?→ (WIN DIRETO|LOSS|EMPATE|TERIA WIN|TERIA LOSS|TERIA EMPATE)",
            audit, re.S):
        if m.group(1):  # expirado não conta
            continue
        results.append(m.group(2))
    streak = 0
    for r in reversed(results):
        if r == "LOSS":
            streak += 1
        else:
            break
    alerts = []
    checks = [
        ("2-losses-seguidos", streak >= 2,
         f"{streak} losses seguidos hoje no placar principal"),
        ("3-sinais-dia", len(delivered) >= 3,
         f"{len(delivered)} sinais oficiais entregues hoje"),
        ("placar-menos-2", wins is not None and losses - wins >= 2,
         f"placar do dia {wins}W-{losses}L"),
    ]
    seen = read_text(f"{BASE}/risco-avisos.txt")
    for key, hit, desc in checks:
        full = f"{today} {key}"
        if hit and full not in seen:
            alerts.append({"limiar": key, "descricao": desc,
                           "sinais_entregues_hoje": len(delivered),
                           "placar": f"{wins}W-{losses}L" if wins is not None else None,
                           "losses_seguidos": streak})
            if not dry:
                append(f"{BASE}/risco-avisos.txt", full)
    return {"avisos_risco": alerts,
            "estado": {"sinais_entregues_hoje": len(delivered),
                       "placar": f"{wins}W-{losses}L" if wins is not None else None,
                       "losses_seguidos": streak}}


# ---------------------------------------------------------------- regime
def regime(now, dry):
    done = read_text(f"{BASE}/regime.txt")
    out = []
    for line in read_text(f"{BASE}/agentes-sombra-ledger.md").splitlines()[-40:]:
        if "TERIA EMITIDO" not in line:
            continue
        m = PATTERN.search(line)
        if not m:
            continue
        (date, confirmed, market, pair, direction, votes, prob, score,
         ema, via, formation, entry_t, close_t) = [g.strip() for g in m.groups()]
        entry = datetime.strptime(
            f"{date} {entry_t}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        key = f"{date} {pair} {direction} {entry_t}"
        age_min = (now - entry).total_seconds() / 60
        if key in done or age_min > 30 or age_min < -15:
            continue
        try:
            candles = fetch(pair)
        except Exception:
            candles = []
        now_ts = now.timestamp()
        closed = [c for c in candles if c["ts"] + 60 <= now_ts + 2]
        if len(closed) < 21 or now_ts - (closed[-1]["ts"] + 60) > 900:
            if age_min <= 10:
                continue  # tenta de novo no próximo poll
            rec = {"chave": key, "regime": "SEM_DADOS"}
        else:
            med = median([c["high"] - c["low"] for c in closed[-20:]])
            price = closed[-1]["close"]
            bps = med / price * 10000 if price else None
            label = ("BAIXA" if bps < 1.5 else "NORMAL" if bps <= 4 else "ALTA")
            point = 0.001 if "JPY" in pair else 0.00001
            rec = {"chave": key, "par": pair, "direcao": direction,
                   "regime": label, "range_mediano_pontos": round(med / point, 1),
                   "range_mediano_bps": round(bps, 2), "preco": price}
        out.append(rec)
        if not dry:
            append(f"{BASE}/regime.txt", key)
            append(f"{BASE}/regime-ledger.md",
                   "- " + json.dumps(rec, ensure_ascii=False))
    return {"regimes": out}


# ---------------------------------------------------------------- saude
def saude(now, dry):
    log = read_text(f"{BASE}/vigia/vigia.log").splitlines()[-400:]
    last_fresh = None
    last_cycle = None
    for line in log:
        m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ciclo \d+ "
                     r"mercado=\w+ pares_ok=(\d+)/5", line)
        if not m:
            continue
        ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        last_cycle = ts
        if int(m.group(2)) >= 3:
            last_fresh = ts
    state_path = f"{BASE}/saude-state.json"
    try:
        state = json.loads(read_text(state_path) or "{}")
    except json.JSONDecodeError:
        state = {}
    fresh_age_min = ((now - last_fresh).total_seconds() / 60
                     if last_fresh else None)
    current = "FRESCO" if (fresh_age_min is not None and fresh_age_min <= 2) \
        else "MORTO" if (fresh_age_min is None or fresh_age_min >= 10) \
        else state.get("estado", "MORTO")
    transition = None
    if state.get("estado") and state["estado"] != current:
        transition = {"de": state["estado"], "para": current,
                      "ultimo_ciclo_fresco": (last_fresh.strftime("%H:%M:%S")
                                              if last_fresh else None),
                      "minutos_sem_fresco": (round(fresh_age_min)
                                             if fresh_age_min is not None else None)}
    if not dry and state.get("estado") != current:
        with open(state_path, "w") as fh:
            json.dump({"estado": current,
                       "desde": now.strftime("%Y-%m-%d %H:%M:%S")}, fh)
    return {"transicao": transition,
            "estado": current,
            "ultimo_ciclo": last_cycle.strftime("%H:%M:%S") if last_cycle else None,
            "minutos_sem_fresco": (round(fresh_age_min)
                                   if fresh_age_min is not None else None)}


# ---------------------------------------------------------------- zona
def zona(now, dry):
    """Área segura de operação (pedido da Aline, 2026-12-25 noite).

    Classifica cada sinal oficial pela posição do preço no range das
    últimas ~60 velas M1 fechadas, em sombra, sem barrar nada:
      AZUL     — espaço livre a favor (PUT no terço superior do range,
                 longe do suporte; CALL no terço inferior, longe da
                 resistência): há caminho para o M3 andar.
      VERMELHA — encostado na barreira contrária (PUT perto do suporte,
                 CALL perto da resistência): pouco espaço, risco de
                 repique contra a operação.
      AMARELA  — meio do range, sem vantagem nem barreira imediata.
    Registra também distância até a barreira em pontos/bps.
    """
    done = read_text(f"{BASE}/zona.txt")
    out = []
    for line in read_text(f"{BASE}/agentes-sombra-ledger.md").splitlines()[-40:]:
        if "TERIA EMITIDO" not in line:
            continue
        m = PATTERN.search(line)
        if not m:
            continue
        (date, confirmed, market, pair, direction, votes, prob, score,
         ema, via, formation, entry_t, close_t) = [g.strip() for g in m.groups()]
        entry = datetime.strptime(
            f"{date} {entry_t}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        key = f"{date} {pair} {direction} {entry_t}"
        age_min = (now - entry).total_seconds() / 60
        if key in done or age_min > 30 or age_min < -15:
            continue
        try:
            candles = fetch(pair, count=100)
        except Exception:
            candles = []
        now_ts = now.timestamp()
        closed = [c for c in candles if c["ts"] + 60 <= now_ts + 2]
        if len(closed) < 61 or now_ts - (closed[-1]["ts"] + 60) > 900:
            if age_min <= 10:
                continue
            rec = {"chave": key, "zona": "SEM_DADOS"}
        else:
            window = closed[-60:]
            hi = max(c["high"] for c in window)
            lo = min(c["low"] for c in window)
            price = closed[-1]["close"]
            pos = (price - lo) / (hi - lo) if hi > lo else 0.5
            if direction == "PUT":
                label = "AZUL" if pos >= 2 / 3 else "VERMELHA" if pos <= 1 / 3 else "AMARELA"
                barrier, barrier_name = lo, "suporte"
            else:
                label = "AZUL" if pos <= 1 / 3 else "VERMELHA" if pos >= 2 / 3 else "AMARELA"
                barrier, barrier_name = hi, "resistencia"
            point = 0.001 if "JPY" in pair else 0.00001
            dist = abs(price - barrier)
            rec = {"chave": key, "par": pair, "direcao": direction,
                   "zona": label, "posicao_no_range_pct": round(pos * 100),
                   "barreira": barrier_name, "preco_barreira": barrier,
                   "distancia_barreira_pontos": round(dist / point, 1),
                   "distancia_barreira_bps": round(dist / price * 10000, 2),
                   "preco": price}
        out.append(rec)
        if not dry:
            append(f"{BASE}/zona.txt", key)
            append(f"{BASE}/zona-ledger.md",
                   "- " + json.dumps(rec, ensure_ascii=False))
    return {"zonas": out}


# ---------------------------------------------------------------- noticias
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CALENDAR_CACHE = f"{BASE}/calendario-cache.json"


def load_calendar(now):
    """Calendário econômico da semana, com cache de 6h em disco."""
    try:
        cached = json.loads(read_text(CALENDAR_CACHE) or "{}")
        if now.timestamp() - cached.get("fetched_at", 0) < 6 * 3600:
            return cached.get("events") or []
    except (json.JSONDecodeError, TypeError):
        pass
    req = urllib.request.Request(
        CALENDAR_URL, headers={"User-Agent": "sniper-agentes-extras/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        events = json.loads(resp.read().decode("utf-8"))
    with open(CALENDAR_CACHE, "w") as fh:
        json.dump({"fetched_at": now.timestamp(), "events": events}, fh)
    return events


def noticias(now, dry):
    """Área azul/vermelha de notícias (definição da Aline, 2026-12-25).

    Para cada sinal oficial, olha o calendário econômico das moedas do par
    ao redor da entrada:
      VERMELHA — notícia de alto impacto a até 30min da entrada
      AMARELA  — impacto médio a até 30min, ou alto entre 30 e 60min
      AZUL     — sem notícia relevante por perto (horário seguro)
    Sombra: registra em noticias-ledger.md, não barra nada.
    """
    done = read_text(f"{BASE}/noticias.txt")
    out = []
    pending = []
    for line in read_text(f"{BASE}/agentes-sombra-ledger.md").splitlines()[-40:]:
        if "TERIA EMITIDO" not in line:
            continue
        m = PATTERN.search(line)
        if not m:
            continue
        (date, confirmed, market, pair, direction, votes, prob, score,
         ema, via, formation, entry_t, close_t) = [g.strip() for g in m.groups()]
        entry = datetime.strptime(
            f"{date} {entry_t}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        key = f"{date} {pair} {direction} {entry_t}"
        age_min = (now - entry).total_seconds() / 60
        if key in done or age_min > 30 or age_min < -15:
            continue
        pending.append((key, pair, direction, entry))
    if not pending:
        return {"noticias": []}
    try:
        events = load_calendar(now)
    except Exception:
        events = None
    for key, pair, direction, entry in pending:
        if events is None:
            if (now - entry).total_seconds() / 60 <= 10:
                continue
            rec = {"chave": key, "area_noticias": "SEM_DADOS"}
        else:
            currencies = {pair[:3], pair[3:6]}
            near = []
            for ev in events:
                if ev.get("country") not in currencies:
                    continue
                try:
                    when = datetime.fromisoformat(ev["date"]).astimezone(TZ)
                except (KeyError, ValueError):
                    continue
                delta_min = abs((when - entry).total_seconds()) / 60
                if delta_min <= 60:
                    near.append({"titulo": ev.get("title"),
                                 "moeda": ev.get("country"),
                                 "impacto": ev.get("impact"),
                                 "horario": when.strftime("%H:%M"),
                                 "minutos_da_entrada": round(delta_min)})
            if any(e["impacto"] == "High" and e["minutos_da_entrada"] <= 30
                   for e in near):
                area = "VERMELHA"
            elif any(e["impacto"] in ("High", "Medium") for e in near):
                area = "AMARELA"
            else:
                area = "AZUL"
            rec = {"chave": key, "par": pair, "direcao": direction,
                   "area_noticias": area, "eventos_proximos": near}
        out.append(rec)
        if not dry:
            append(f"{BASE}/noticias.txt", key)
            append(f"{BASE}/noticias-ledger.md",
                   "- " + json.dumps(rec, ensure_ascii=False))
    return {"noticias": out}


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    dry = "--dry" in sys.argv
    now = datetime.now(TZ)
    fn = {"risco": risco, "regime": regime, "saude": saude,
          "zona": zona, "noticias": noticias}.get(mode)
    if not fn:
        print(json.dumps({"erro": "uso: agentes_extras.py risco|regime|saude|zona|noticias"}))
        return
    print(json.dumps(fn(now, dry), ensure_ascii=False))


if __name__ == "__main__":
    main()
