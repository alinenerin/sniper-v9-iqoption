"""Build the detailed, read-only scan summary posted to the requesting issue.

The summary is presentation only: it never approves, vetoes, or executes.
It surfaces score, confirmed direction, directional votes, approval/actionable
state, and the complete deduplicated blocking reasons for every pair so a
blocked scan can be audited without opening the raw report artifact.
"""
from __future__ import annotations

import argparse
import copy
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_OK_STATUSES = {"ok", "inference_ok", "executed", "completed", "success", "ready"}
# Advisory components are shown for transparency but labelled as such; they
# are not, by themselves, approval gates.
_ADVISORY = {"finbert", "news_api", "liquidity", "probability_engine",
             "mem0_semantic", "paper_performance", "lse", "cycle_catalog"}


def _analyses(report: dict[str, Any], book_name: str) -> list[dict[str, Any]]:
    book = report.get(book_name) if isinstance(report, dict) else None
    rows = book.get("analyses") if isinstance(book, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _is_otc_book(report: dict[str, Any], analyses: list[dict[str, Any]]) -> bool:
    inputs = report.get("inputs") if isinstance(report.get("inputs"), dict) else {}
    if inputs.get("otc_only") is True:
        return True
    return bool(analyses) and all(
        str(item.get("market") or "").lower() == "otc"
        or str(item.get("symbol") or "").upper().endswith("-OTC")
        for item in analyses)


def _score_text(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.1f}"
    return "—"


def _vote_text(item: dict[str, Any]) -> str:
    votes = item.get("direction_votes") if isinstance(item.get("direction_votes"), dict) else {}

    def one(name: str) -> str:
        vote = str(votes.get(name) or "").upper()
        return vote if vote in {"CALL", "PUT"} else "—"

    return f"{one('smc')}/{one('xgboost')}/{one('m5_engine')}"


def _reasons(item: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    for key in ("vetoes", "actionability_reasons"):
        values = item.get(key)
        if isinstance(values, (list, tuple)):
            reasons.extend(str(value) for value in values if value)
    components = item.get("components") if isinstance(item.get("components"), dict) else {}
    for name, component in components.items():
        if not isinstance(component, dict):
            continue
        status = str(component.get("status") or "").lower()
        if status in _OK_STATUSES:
            continue
        reason = component.get("reason") or status or "unavailable"
        label = f"{name}: {reason}"
        if name in _ADVISORY:
            label += " (consultivo)"
        reasons.append(label)
    # Preserve order, drop exact duplicates (the same fact often appears in
    # both vetoes and actionability_reasons).
    return list(dict.fromkeys(reasons))


def _filters_text(item: dict[str, Any]) -> str:
    """One short advisory line, only when a candle filter actually fired."""
    filters = item.get("candle_filters")
    if not isinstance(filters, dict):
        return ""
    parts: list[str] = []
    marubozu = filters.get("marubozu") if isinstance(filters.get("marubozu"), dict) else {}
    if marubozu.get("detected") is True and marubozu.get("direction") in {"CALL", "PUT"}:
        parts.append(f"marubozu {marubozu['direction']}")
    wick = filters.get("wick_rejection") if isinstance(filters.get("wick_rejection"), dict) else {}
    if wick.get("detected") is True and wick.get("direction") in {"CALL", "PUT"}:
        parts.append(f"pavio rejeição {wick['direction']}")
    cascade = filters.get("ema_cascade") if isinstance(filters.get("ema_cascade"), dict) else {}
    if cascade.get("aligned") is True and cascade.get("direction") in {"CALL", "PUT"}:
        parts.append(f"EMA {cascade.get('strength')}/{cascade.get('max_strength')} {cascade['direction']}")
    if filters.get("payout_ok") is False:
        parts.append("payout <80%")
    calendar = item.get("economic_calendar")
    if isinstance(calendar, dict) and calendar.get("in_risk_window") is True:
        parts.append("janela de notícia HIGH (consultivo)")
    return " · ".join(parts)


def _num_text(value: Any, digits: int = 5) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.{digits}f}".rstrip("0").rstrip(".") or "0"
    return "indisponível"


def _forex_detail_lines(book: dict[str, Any],
                        analyses: list[dict[str, Any]]) -> list[str]:
    """Forex Supreme detail: ranking, decision, gates, plan, weekly.

    Presentation only, from fields the report already carries
    (``forex.supreme_ranking`` and per-analysis ``forex_supreme``).
    Absent fields are shown as unavailable, never invented.
    """
    lines: list[str] = []
    ranking_block = book.get("supreme_ranking") if isinstance(book, dict) else None
    ranking = ranking_block.get("ranking") if isinstance(ranking_block, dict) else None
    if isinstance(ranking, list) and ranking:
        lines += ["**Ranking Forex Supreme (4 pares principais):**", "",
                  "| Par | Score | Direção | Decisão |", "|---|---:|---|---|"]
        for row in ranking:
            if not isinstance(row, dict):
                continue
            lines.append(
                f"| {row.get('symbol', '?')} | {_score_text(row.get('score'))} | "
                f"{row.get('direction') or '—'} | {row.get('decision') or 'indisponível'} |")
        lines.append("")
        best = ranking_block.get("best_setup") if isinstance(ranking_block, dict) else None
        lines += [f"**Melhor setup Forex:** {best or 'nenhum aprovado'}", ""]

    for item in analyses:
        supreme = item.get("forex_supreme")
        if not isinstance(supreme, dict):
            continue
        symbol = item.get("symbol", "?")
        decision = supreme.get("decision") or "indisponível"
        direction = supreme.get("direction") or "—"
        lines.append(f"**Forex Supreme — {symbol}: {decision}** "
                     f"(direção {direction}, score {_score_text(supreme.get('score'))} "
                     f"/ mínimo {_num_text(supreme.get('score_minimum'), 1)})")
        gates = supreme.get("gates")
        if isinstance(gates, dict) and gates:
            for name, gate in gates.items():
                if not isinstance(gate, dict):
                    continue
                if gate.get("passed") is True:
                    lines.append(f"- gate {name}: aprovado")
                else:
                    reason = gate.get("reason") or "motivo indisponível"
                    lines.append(f"- gate {name}: reprovado ({reason})")
        else:
            reasons = supreme.get("reasons")
            detail = "; ".join(str(r) for r in reasons) if isinstance(reasons, list) and reasons \
                else "indisponível"
            lines.append(f"- gates: indisponível ({detail})")
        plan = supreme.get("plan") if supreme.get("approved") is True else None
        if isinstance(plan, dict):
            lines.append(
                "- plano: entrada "
                f"{_num_text(plan.get('entry_reference'))} · stop "
                f"{_num_text(plan.get('stop'))} ({_num_text(plan.get('stop_pips'), 1)} pips) · "
                f"TP1 {_num_text(plan.get('tp1'))} ({_num_text(plan.get('tp1_pips'), 1)} pips · "
                f"{_num_text(plan.get('tp1_r'), 2)}R) · TP2 {_num_text(plan.get('tp2'))} "
                f"({_num_text(plan.get('tp2_pips'), 1)} pips · {_num_text(plan.get('tp2_r'), 2)}R) · "
                f"breakeven: {plan.get('breakeven_rule') or 'indisponível'} · "
                f"risco {_num_text(plan.get('risk_pct'), 2)}% "
                f"(US$ {_num_text(plan.get('risk_amount'), 2)}) · "
                f"lote {_num_text(plan.get('lots'), 3)} · "
                f"pip {_num_text(plan.get('pip_size'), 4)}")
        weekly = supreme.get("weekly")
        if isinstance(weekly, dict):
            lines.append(
                "- gestão semanal: "
                f"{'permitido' if weekly.get('allowed') is True else 'bloqueado'} · "
                f"operações hoje {_num_text(weekly.get('trades_today'), 0)} · "
                f"na semana {_num_text(weekly.get('trades_week'), 0)} · "
                f"perdas na semana {_num_text(weekly.get('losses_week'), 0)} · "
                "zero Gale")
        if supreme.get("approved") is True:
            message = str(supreme.get("user_message") or item.get("user_message") or "").strip()
            if message:
                lines += ["", message]
        lines.append("")
    return lines


def _epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def build_issue_summary(report: dict[str, Any] | None,
                        run_url: str | None = None,
                        now_epoch: float | None = None) -> str:
    """Return the markdown issue comment for a scan report (never raises).

    Publication checkpoint: delivery validity is re-checked at render time
    (the last step before the issue comment). Signals whose entry/setup
    validity no longer has the publication margin are labelled expired and
    never shown as official/actionable.
    """
    report = copy.deepcopy(report) if isinstance(report, dict) else {}
    now = time.time() if now_epoch is None else float(now_epoch)
    if report:
        try:
            from scripts.signal_reporting import enforce_delivery_validity
            enforce_delivery_validity(
                _analyses(report, "binary") + _analyses(report, "forex"),
                now_epoch=now)
            # Ranking must not keep an expired setup as best.
            forex_book = report.get("forex") if isinstance(report.get("forex"), dict) else {}
            ranking = forex_book.get("supreme_ranking") if isinstance(forex_book, dict) else None
            if isinstance(ranking, dict):
                approved = {str(a.get("symbol")) for a in _analyses(report, "forex")
                            if (a.get("forex_supreme") or {}).get("approved") is True}
                if ranking.get("best_setup") not in approved:
                    ranking["best_setup"] = None
                for row in ranking.get("ranking") or []:
                    if isinstance(row, dict) and row.get("symbol") not in approved \
                            and row.get("decision") == "SETUP_FORTE":
                        row["decision"] = "AGUARDAR (expirado)"
        except Exception:
            pass  # presentation must never raise; report-side check already ran
    lines = ["## Resultado do Scan (somente leitura)", ""]

    if not report:
        lines += ["**Status:** falhou antes de gerar o relatório.", "",
                  "Consulte os logs desta execução para identificar a etapa que falhou."]
        if run_url:
            lines += ["", f"Execução: {run_url}"]
        return "\n".join(lines) + "\n"

    # Official actionable signals first, in Aline's Muse Trading format.
    for book_name in ("binary", "forex"):
        for item in _analyses(report, book_name):
            message = str(item.get("user_message") or "").strip()
            if item.get("signal_actionable") is True and "SINAL OFICIAL" in message:
                lines += [message, ""]

    binary_analyses = _analyses(report, "binary")
    otc_book = _is_otc_book(report, binary_analyses)
    lines += [
        f"**Mercado:** {'OTC' if otc_book else 'REAL (binárias + Forex)'}",
        f"**Modo:** {report.get('mode', 'desconhecido')}",
        f"**Execução de operações:** permitida = {report.get('execution_allowed', 'desconhecido')}",
        f"**Data UTC:** {report.get('timestamp_utc', 'não informada')}",
    ]
    reported_epoch = _epoch(report.get("timestamp_utc"))
    if reported_epoch is not None:
        lines.append(f"**Idade do relatório na publicação:** "
                     f"{max(0.0, now - reported_epoch):.0f}s")
    for book_name in ("binary", "forex"):
        for item in _analyses(report, book_name):
            entry = item.get("entry_timing") or {}
            supreme = item.get("forex_supreme") or {}
            deadline = None
            if book_name == "forex" and supreme.get("approved") is True:
                deadline = _epoch(supreme.get("valid_until_epoch")
                                  or supreme.get("valid_until_utc"))
            elif item.get("signal_actionable") is True:
                deadline = _epoch(entry.get("entry_timestamp")
                                  or entry.get("entry_at_utc"))
            if deadline is not None:
                lines.append(
                    f"**Validade restante {item.get('symbol', '?')} "
                    f"({book_name}):** {deadline - now:.0f}s até "
                    f"{'fim da validade do setup' if book_name == 'forex' else 'a entrada'}")
            if item.get("timing_status") == "EXPIRED" or supreme.get("expired") is True:
                lines.append(
                    f"**Sinal expirado {item.get('symbol', '?')} ({book_name}):** "
                    "SIGNAL_EXPIRED_BEFORE_DELIVERY — não operar este sinal")
    lines.append("")

    for book_name in ("binary", "forex"):
        book = report.get(book_name) if isinstance(report.get(book_name), dict) else {}
        analyses = _analyses(report, book_name)
        title = book_name.upper()
        if book_name == "binary" and _is_otc_book(report, analyses):
            title = "BINARY — OTC"
        lines += [f"### {title} — {book.get('status', 'sem status')}",
                  f"Pares no relatório: {len(analyses)}", ""]
        if not analyses:
            continue
        lines += ["| Par | Score | Direção | Votos SMC/XGB/M5 | Aprovado | Acionável |",
                  "|---|---:|---|---|:---:|:---:|"]
        for item in analyses:
            direction = str(item.get("direction_confirmed") or "NEUTRAL").upper()
            lines.append(
                f"| {item.get('symbol', '?')} | {_score_text(item.get('score'))} | "
                f"{direction} | {_vote_text(item)} | "
                f"{'sim' if item.get('approved') is True else 'não'} | "
                f"{'sim' if item.get('signal_actionable') is True else 'não'} |"
            )
        lines.append("")
        blocked = [(item, _reasons(item)) for item in analyses]
        blocked = [(item, reasons) for item, reasons in blocked if reasons]
        if blocked:
            lines.append("**Motivos por par:**")
            for item, reasons in blocked:
                lines.append(f"- **{item.get('symbol', '?')}**: {'; '.join(reasons)}")
            lines.append("")
        filtered = [(item, _filters_text(item)) for item in analyses]
        filtered = [(item, text) for item, text in filtered if text]
        if filtered:
            lines.append("**Filtros consultivos (não afetam aprovação):**")
            for item, text in filtered:
                lines.append(f"- **{item.get('symbol', '?')}**: filtros: {text}")
            lines.append("")
        if book_name == "forex":
            lines += _forex_detail_lines(book, analyses)

    lines.append("**Segurança:** relatório somente leitura; nenhum comando de operação foi habilitado.")
    if run_url:
        lines += ["", f"Execução: {run_url}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", nargs="?", default="reports/latest_scan.json",
                        help="Caminho do latest_scan.json (padrão: reports/latest_scan.json)")
    parser.add_argument("--run-url", default=None, help="URL da execução no GitHub Actions")
    parser.add_argument("--output", default=None,
                        help="Arquivo markdown de saída (padrão: stdout)")
    args = parser.parse_args(argv)

    path = Path(args.report)
    report: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            report = loaded if isinstance(loaded, dict) else {}
        except (OSError, json.JSONDecodeError):
            report = {}
    summary = build_issue_summary(report, run_url=args.run_url)
    if args.output:
        Path(args.output).write_text(summary, encoding="utf-8")
    else:
        print(summary, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
