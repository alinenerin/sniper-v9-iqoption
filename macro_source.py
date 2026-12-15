"""Read-only TradingView 1-minute DXY/VIX with same-row timestamps.

Values, change and the M1 bar timestamp are requested from the same TradingView
scanner observation. The timestamp is explicitly a bar timestamp (not exchange
tick time). Delayed feeds and observations outside the freshness window fail
closed; no Yahoo timestamp is joined to TradingView values.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen

TRADINGVIEW_URL = "https://scanner.tradingview.com/america/scan"
SYMBOLS = {"dxy": ("TVC:DXY", "DXY"), "vix": ("TVC:VIX", "VIX")}
MAX_TIMESTAMP_AGE_SECONDS = 300
MAX_FUTURE_SKEW_SECONDS = 30
ALLOWED_UPDATE_MODES = {"streaming"}
USER_AGENT = "BinaryQuantX/1.0"


def _timestamp_freshness(epoch, now=None):
    observed = time.time() if now is None else float(now)
    age = observed - float(epoch)
    if age < -MAX_FUTURE_SKEW_SECONDS:
        return False, round(age, 3), "future_timestamp"
    if age > MAX_TIMESTAMP_AGE_SECONDS:
        return False, round(age, 3), "stale_timestamp"
    return True, round(max(0.0, age), 3), "fresh"


def _utc(epoch):
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def _parse_response(payload, *, now=None):
    """Strictly parse TradingView rows; timestamp and price stay in one row."""
    observed = time.time() if now is None else float(now)
    if type(payload) is not dict or type(payload.get("data")) is not list:
        raise ValueError("TRADINGVIEW_RESPONSE_SCHEMA_INVALID")
    rows = {}
    for row in payload["data"]:
        if type(row) is not dict or type(row.get("s")) is not str:
            continue
        if row["s"] in rows:
            raise ValueError("TRADINGVIEW_DUPLICATE_SYMBOL")
        values = row.get("d")
        if type(values) is not list or len(values) < 4:
            continue
        rows[row["s"]] = values

    symbols = {}
    errors = []
    for name, (ticker, display) in SYMBOLS.items():
        values = rows.get(ticker)
        if not values:
            symbols[name] = {
                "ticker": ticker, "value": None, "change_pct": None,
                "bar_timestamp_utc": None, "bar_timestamp_epoch": None,
                "bar_timestamp_available": False, "bar_age_seconds": None,
                "bar_freshness": "unavailable", "update_mode": None,
                "status": "blocked", "reason": "QUOTE_UNAVAILABLE",
                "read_only": True,
            }
            errors.append(f"{display}_QUOTE_UNAVAILABLE")
            continue
        value, change, epoch, update_mode = values[:4]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value))):
            errors.append(f"{display}_VALUE_INVALID")
            symbols[name] = {"ticker": ticker, "value": None, "change_pct": None,
                             "status": "blocked", "reason": "VALUE_INVALID",
                             "read_only": True}
            continue
        if (isinstance(epoch, bool) or not isinstance(epoch, (int, float))
                or not math.isfinite(float(epoch)) or epoch <= 0):
            errors.append(f"{display}_TIMESTAMP_UNAVAILABLE")
            symbols[name] = {"ticker": ticker, "value": None, "change_pct": None,
                             "bar_timestamp_utc": None,
                             "bar_timestamp_available": False,
                             "bar_freshness": "unavailable", "update_mode": update_mode,
                             "status": "blocked", "reason": "TIMESTAMP_UNAVAILABLE",
                             "read_only": True}
            continue
        fresh, age, freshness = _timestamp_freshness(epoch, now=observed)
        mode_ok = update_mode in ALLOWED_UPDATE_MODES
        status = "ok" if fresh and mode_ok else "blocked"
        reason = None if status == "ok" else (
            freshness.upper() if not fresh else "DELAYED_OR_UNVERIFIED_UPDATE_MODE")
        item = {
            "ticker": ticker, "value": float(value) if status == "ok" else None,
            "change_pct": float(change) if isinstance(change, (int, float))
                          and not isinstance(change, bool) and math.isfinite(float(change)) else None,
            "bar_timestamp_utc": _utc(epoch),
            "bar_timestamp_epoch": float(epoch),
            "bar_timestamp_available": True,
            "bar_age_seconds": age,
            "bar_freshness": freshness,
            "timestamp_source": "same TradingView M1 scanner row as value",
            "timestamp_semantics": "1-minute bar timestamp; not exchange tick timestamp",
            "update_mode": update_mode,
            "status": status, "reason": reason, "read_only": True,
        }
        symbols[name] = item
        if status != "ok":
            errors.append(f"{display}_{reason}")
    return {"ok": not errors, "source": "TradingView scanner M1",
            "provider": "TradingView", "symbols": symbols,
            "request_url": TRADINGVIEW_URL, "quote_timestamp_freshness_max_age_seconds": MAX_TIMESTAMP_AGE_SECONDS,
            "timestamp_semantics": "Per-symbol M1 bar timestamp from same row as value, not tick time",
            "request_timestamp_utc": _utc(observed),
            "response_timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "quote_timestamps_available": all(x.get("bar_timestamp_available") is True for x in symbols.values()),
            "quote_timestamp_freshness_status": "fresh" if not errors else "stale_or_unavailable",
            "read_only": True, "execution_allowed": False,
            "reason": None if not errors else "MACRO_QUOTES_NOT_VERIFIED_FRESH:" + ";".join(errors)}


def _fetch_tradingview(timeout):
    columns = ["close|1", "change|1", "time|1", "update_mode"]
    body = {"symbols": {"tickers": [ticker for ticker, _ in SYMBOLS.values()],
                        "query": {"types": []}}, "columns": columns}
    request = Request(TRADINGVIEW_URL, data=json.dumps(body, separators=(",", ":")).encode(),
                      headers={"Content-Type": "application/json", "Accept": "application/json",
                               "User-Agent": USER_AGENT})
    with urlopen(request, timeout=timeout) as response:
        raw = response.read()
        status = getattr(response, "status", None)
        headers = getattr(response, "headers", {})
    if status != 200:
        raise ValueError("TRADINGVIEW_HTTP_STATUS")
    payload = json.loads(raw.decode("utf-8"))
    return payload, raw, {key: headers.get(key) for key in ("Date", "Content-Type")
                          if headers.get(key) is not None}


def fetch_macro(timeout=20):
    request_epoch = time.time()
    try:
        payload, raw, headers = _fetch_tradingview(timeout)
        out = _parse_response(payload, now=time.time())
        out["request_timestamp_utc"] = _utc(request_epoch)
        out["raw_response_sha256"] = hashlib.sha256(raw).hexdigest()
        out["response_headers"] = headers
        out["http_status"] = 200
        return out
    except Exception as exc:
        return {"ok": False, "source": "TradingView scanner M1", "provider": "TradingView",
                "symbols": {}, "request_url": TRADINGVIEW_URL,
                "request_timestamp_utc": _utc(request_epoch),
                "response_timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "quote_timestamps_available": False,
                "quote_timestamp_freshness_status": "stale_or_unavailable",
                "read_only": True, "execution_allowed": False,
                "reason": "TRADINGVIEW_MACRO_UNAVAILABLE:" + type(exc).__name__}
