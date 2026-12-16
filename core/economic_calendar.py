"""Advisory economic-calendar risk windows (legacy sniper-v12 idea).

The v12 rules avoided entries 30 minutes before and 10 minutes after a
HIGH-impact economic event. Here that is a pure, consultive evaluation:
it reports whether a symbol sits in a risk window but never blocks a
signal. It can be promoted to a gate later, after its effect is measured.

Data source: core.calendar_feed (ForexFactory/FairEconomy JSON, 1h
cache) feeds the Forex Supreme gate via the scan report; see that module.
The repository also has news/macro
context (FinBERT via ``scripts/run_finbert_inference.py``, macro snapshot
via ``scripts/fetch_tradingview_macro.py`` / ``reports/macro_data.json``,
news shield in ``core/integrations/``), but none of them exposes scheduled
HIGH-impact events with currency + timestamp. When such a feed exists it
should pass events shaped ``{"time_utc": ..., "impact": "HIGH",
"currency": "USD"}`` to :func:`evaluate_calendar_risk`; until then callers
report ``calendar_unavailable`` explicitly instead of pretending safety.

Pure functions, no I/O, read-only, ``execution_allowed`` always False.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

BEFORE_EVENT_MINUTES = 30
AFTER_EVENT_MINUTES = 10
HIGH_IMPACTS = {"HIGH", "HIGH_IMPACT", "RED", "3"}


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _currencies(symbol: str) -> list[str]:
    cleaned = "".join(ch for ch in str(symbol or "").upper() if ch.isalpha())
    cleaned = cleaned.replace("OTC", "")
    if len(cleaned) >= 6:
        return [cleaned[:3], cleaned[3:6]]
    return [cleaned] if cleaned else []


def evaluate_calendar_risk(events: Iterable[Mapping[str, Any]] | None,
                           symbol: str,
                           at: Any = None,
                           before_minutes: float = BEFORE_EVENT_MINUTES,
                           after_minutes: float = AFTER_EVENT_MINUTES) -> dict[str, Any]:
    """Return advisory calendar risk for ``symbol`` at instant ``at``.

    ``at`` accepts epoch seconds, a datetime, or an ISO-8601 string; when
    omitted the current UTC time is used. With no events the status is
    ``calendar_unavailable`` and ``in_risk_window`` is None (unknown),
    never a false "safe".
    """
    moment = _epoch(at)
    if moment is None:
        moment = datetime.now(timezone.utc).timestamp()
    base: dict[str, Any] = {
        "symbol": str(symbol or "").upper(),
        "currencies": _currencies(symbol),
        "window_before_minutes": before_minutes,
        "window_after_minutes": after_minutes,
        "advisory": True,
        "affects_approval": False,
        "read_only": True,
        "execution_allowed": False,
    }
    rows = [event for event in (events or []) if isinstance(event, Mapping)]
    if not rows:
        return {**base, "status": "calendar_unavailable",
                "in_risk_window": None, "events_considered": 0,
                "nearest_event": None}
    currencies = set(base["currencies"])
    considered = 0
    nearest: dict[str, Any] | None = None
    in_window = False
    for event in rows:
        impact = str(event.get("impact") or "").strip().upper()
        currency = str(event.get("currency") or "").strip().upper()
        event_epoch = _epoch(event.get("time_utc", event.get("time")))
        if impact not in HIGH_IMPACTS or event_epoch is None:
            continue
        if currencies and currency and currency not in currencies:
            continue
        considered += 1
        delta_minutes = (event_epoch - moment) / 60.0
        # Risk window: [event-30min, event+10min] inclusive.
        if -after_minutes <= delta_minutes <= before_minutes:
            in_window = True
        candidate = {
            "currency": currency or None,
            "impact": impact,
            "time_utc": datetime.fromtimestamp(
                event_epoch, timezone.utc).isoformat(),
            "minutes_until_event": round(delta_minutes, 2),
            "title": event.get("title") or event.get("event"),
            "forecast": event.get("forecast"),
            "previous": event.get("previous"),
        }
        if nearest is None or abs(delta_minutes) < abs(
                nearest["minutes_until_event"]):
            nearest = candidate
    return {**base, "status": "ok", "in_risk_window": in_window,
            "events_considered": considered, "nearest_event": nearest}
