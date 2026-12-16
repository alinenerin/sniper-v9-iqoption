"""Economic-calendar feed client (ForexFactory/FairEconomy JSON).

Small, polite client for the machine-readable weekly calendar feed:
one request at most per cache TTL (default 1h), short timeout, bounded
retries with backoff, honest User-Agent, personal use, no redistribution.
Any failure returns an explicit unavailable status -- events are never
invented. Read-only; ``execution_allowed`` is always False.

Feed rows look like ``{"title": "CPI m/m", "country": "USD",
"date": "2026-12-16T08:30:00-05:00", "impact": "High",
"forecast": "0.2%", "previous": "0.3%"}``. Parsed events use the shape
``core.economic_calendar.evaluate_calendar_risk`` consumes.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
USER_AGENT = "sniper-v9-readonly-calendar/1.0 (personal use)"
DEFAULT_CACHE_PATH = Path(os.getenv(
    "FOREX_CALENDAR_CACHE", "reports/economic_calendar_cache.json"))
DEFAULT_TTL_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 8


def parse_feed(payload: Any) -> list[dict[str, Any]]:
    """Parse raw feed JSON into normalized events; bad rows are skipped."""
    if not isinstance(payload, list):
        return []
    events: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        currency = str(row.get("country") or row.get("currency") or "").strip().upper()
        impact = str(row.get("impact") or "").strip().upper()
        raw_date = str(row.get("date") or row.get("time_utc") or "").strip()
        if not title or not currency or not impact or not raw_date:
            continue
        try:
            moment = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        events.append({
            "title": title,
            "currency": currency,
            "impact": impact,
            "time_utc": moment.astimezone(timezone.utc).isoformat(),
            "forecast": str(row.get("forecast") or "") or None,
            "previous": str(row.get("previous") or "") or None,
            "source": "forexfactory_faireconomy_feed",
        })
    return events


def _http_get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_calendar_events(
        cache_path: Path | str | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        retries: int = 2,
        backoff_seconds: float = 1.0,
        fetcher: Callable[[str, float], bytes] | None = None,
        now: float | None = None) -> dict[str, Any]:
    """Return ``{status, events, ...}``; status ok | calendar_unavailable.

    Serves the local cache while it is younger than ``ttl_seconds`` so the
    feed is hit at most once an hour. On network/parse failure a stale
    cache is NOT served as fresh: status is ``calendar_unavailable`` with
    the reason, and the news gate stays fail-closed.
    """
    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
    moment = time.time() if now is None else now
    base = {"read_only": True, "execution_allowed": False,
            "source": "forexfactory_faireconomy_feed"}
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        age = moment - float(cached["fetched_at"])
        if 0 <= age < ttl_seconds and isinstance(cached.get("events"), list):
            return {**base, "status": "ok", "events": cached["events"],
                    "from_cache": True, "cache_age_seconds": round(age, 1)}
    except Exception:
        pass  # missing/corrupt cache -> fetch
    get = fetcher or _http_get
    last_error: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        try:
            payload = json.loads(get(FEED_URL, timeout_seconds).decode("utf-8"))
            events = parse_feed(payload)
            if not events:
                raise ValueError("feed returned no parseable events")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(
                    {"fetched_at": moment, "events": events}),
                    encoding="utf-8")
            except Exception:
                pass  # cache is best-effort
            return {**base, "status": "ok", "events": events,
                    "from_cache": False, "cache_age_seconds": 0.0}
        except Exception as exc:  # network, HTTP, JSON, empty feed
            last_error = exc
            if attempt < retries and backoff_seconds > 0:
                time.sleep(backoff_seconds * (2 ** attempt))
    return {**base, "status": "calendar_unavailable", "events": [],
            "from_cache": False,
            "reason": f"CALENDAR_FEED_UNAVAILABLE:{type(last_error).__name__}"}
