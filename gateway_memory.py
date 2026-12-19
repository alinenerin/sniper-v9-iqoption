"""In-memory candle store for the read-only gateway (pure, testable).

The gateway keeps M1/M5 candles for the 10 real + 10 OTC symbols in memory,
refreshed continuously in background. The candles endpoint answers from
memory when the stored window is deep and fresh enough, and only calls the
provider for what is missing or too old. Freshness is always reported
honestly: memory never disguises stale data as fresh.
"""
from __future__ import annotations

import time
from typing import Any

from live_stream_cache import merge_rows

REAL_SYMBOLS = ['EURUSD', 'GBPUSD', 'USDJPY', 'AUDUSD', 'USDCAD',
                'USDCHF', 'NZDUSD', 'EURGBP', 'EURJPY', 'GBPJPY']
OTC_SYMBOLS = [f'{symbol}-OTC' for symbol in REAL_SYMBOLS]
ALL_SYMBOLS = REAL_SYMBOLS + OTC_SYMBOLS

# Depth kept in memory per symbol/interval. Consumers need at most ~150 M1
# and ~60 M5; the caps keep the Render free instance memory bounded
# (20 symbols x (400 + 160) small rows).
MEMORY_CAPS = {60: 400, 300: 160}
# Seed depth requested from the provider on first fill / refill.
SEED_COUNTS = {60: 260, 300: 80}
# A memory window is served only while its last CLOSED candle is this young
# (age measured from candle close, same basis as the rest of the system).
MAX_CLOSED_AGE = {60: 90.0, 300: 360.0}
# Background refresh cadence: an entry is due when its last successful
# provider update is older than this.
REFRESH_AFTER = {60: 40.0, 300: 240.0}
# Minimum depth for an entry to count as fresh in health reporting
# (same contract minimums the candles endpoint validates against).
REQUIRED_ROWS = {60: 120, 300: 30}
# Per-entry failure backoff: a symbol whose provider fetch keeps returning
# empty must not monopolise the single-flight collector while every other
# entry ages out (observed 2026-12-19: memory went stale gateway-wide).
FAILURE_BACKOFF_BASE = 5.0
FAILURE_BACKOFF_CAP = 120.0


def last_closed_age(rows: Any, interval: int, now: float | None = None) -> float | None:
    """Seconds since the last closed candle closed; None when unknown."""
    observed = time.time() if now is None else float(now)
    latest_closed = None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            ts = float(row.get('timestamp'))
        except (TypeError, ValueError):
            continue
        if ts + interval <= observed and (latest_closed is None or ts > latest_closed):
            latest_closed = ts
    if latest_closed is None:
        return None
    return max(0.0, observed - (latest_closed + interval))


class CandleMemory:
    """Thread-unsafe by design: callers hold the gateway lock."""

    def __init__(self, cache: dict | None = None):
        # Reuse the gateway's existing _candle_cache dict so the warm
        # collector and the memory collector share one store.
        self.cache: dict[tuple[str, int], list[dict]] = cache if cache is not None else {}
        self.updated: dict[tuple[str, int], float] = {}
        self.failures: dict[tuple[str, int], int] = {}
        self.next_retry: dict[tuple[str, int], float] = {}
        self.last_error: dict[tuple[str, int], str] = {}

    def put(self, symbol: str, interval: int, rows: Any,
            now: float | None = None) -> int:
        interval = int(interval)
        cap = MEMORY_CAPS.get(interval, 400)
        merged = merge_rows(self.cache.get((symbol, interval), []), rows, cap)
        if merged:
            self.cache[(symbol, interval)] = merged
            self.updated[(symbol, interval)] = time.time() if now is None else float(now)
            self.failures.pop((symbol, interval), None)
            self.next_retry.pop((symbol, interval), None)
            self.last_error.pop((symbol, interval), None)
        return len(merged)

    def record_failure(self, symbol: str, interval: int, reason: str,
                       now: float | None = None) -> float:
        """Register a failed/empty provider fetch; return backoff seconds.

        The entry is skipped by the collector until the backoff expires so
        other symbols keep refreshing; an explicit candles() request for
        this symbol still fetches immediately (due() only gates the
        background collector).
        """
        observed = time.time() if now is None else float(now)
        key = (symbol, int(interval))
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        self.last_error[key] = str(reason)[:80]
        backoff = min(FAILURE_BACKOFF_CAP,
                      FAILURE_BACKOFF_BASE * (2 ** (count - 1)))
        self.next_retry[key] = observed + backoff
        return backoff

    def get(self, symbol: str, interval: int) -> list[dict]:
        return list(self.cache.get((symbol, int(interval)), []))

    def servable(self, symbol: str, interval: int, required: int,
                 now: float | None = None) -> tuple[list[dict], float | None]:
        """Rows + last-closed age when memory may answer, else ([], age)."""
        interval = int(interval)
        rows = self.get(symbol, interval)
        age = last_closed_age(rows, interval, now=now)
        if len(rows) < int(required) or age is None:
            return [], age
        if age > MAX_CLOSED_AGE.get(interval, 90.0):
            return [], age
        return rows, age

    def due(self, symbol: str, interval: int, required: int,
            now: float | None = None) -> bool:
        """True when the background collector should refresh this entry."""
        observed = time.time() if now is None else float(now)
        if observed < self.next_retry.get((symbol, int(interval)), 0.0):
            return False
        rows, _age = self.servable(symbol, interval, required, now=observed)
        if not rows:
            return True
        updated = self.updated.get((symbol, int(interval)))
        if updated is None:
            return True
        return observed - updated >= REFRESH_AFTER.get(int(interval), 40.0)

    def status(self, now: float | None = None) -> dict:
        observed = time.time() if now is None else float(now)
        entries = {}
        for symbol in ALL_SYMBOLS:
            for interval in (60, 300):
                rows = self.cache.get((symbol, interval), [])
                entries[f'{symbol}:{interval}'] = {
                    'rows': len(rows),
                    'last_closed_age_seconds': (
                        None if not rows else
                        round(last_closed_age(rows, interval, now=observed) or -1, 1)),
                    'updated_ago_seconds': (
                        None if (symbol, interval) not in self.updated else
                        round(observed - self.updated[(symbol, interval)], 1)),
                    'consecutive_failures': self.failures.get((symbol, interval), 0),
                    'last_error': self.last_error.get((symbol, interval)),
                    'retry_in_seconds': (
                        None if (symbol, interval) not in self.next_retry else
                        max(0.0, round(self.next_retry[(symbol, interval)] - observed, 1))),
                }
        return {'symbols': len(ALL_SYMBOLS), 'entries': entries,
                'entries_with_data': sum(1 for e in entries.values() if e['rows'] > 0),
                'read_only': True, 'execution_allowed': False}

    def health(self, now: float | None = None) -> dict:
        """Honest candle-freshness summary for /health (no invented data)."""
        observed = time.time() if now is None else float(now)
        fresh = stale = empty = 0
        freshest_age = None
        for symbol in ALL_SYMBOLS:
            for interval in (60, 300):
                rows, age = self.servable(symbol, interval,
                                          REQUIRED_ROWS[interval], now=observed)
                if rows:
                    fresh += 1
                    if age is not None and (freshest_age is None or age < freshest_age):
                        freshest_age = age
                elif self.cache.get((symbol, interval)):
                    stale += 1
                else:
                    empty += 1
        return {
            'candles_fresh': fresh > 0,
            'fresh_entries': fresh,
            'stale_entries': stale,
            'empty_entries': empty,
            'total_entries': len(ALL_SYMBOLS) * 2,
            'freshest_last_closed_age_seconds': (
                None if freshest_age is None else round(freshest_age, 1)),
            'entries_in_backoff': sum(
                1 for retry_at in self.next_retry.values() if retry_at > observed),
        }
