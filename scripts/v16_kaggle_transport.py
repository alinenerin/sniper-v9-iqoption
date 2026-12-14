"""Offline-capable authenticated transport primitives for V16 -> private Kaggle.

This module does NOT add/enable an HTTP route, fetch candles, read credentials,
contact IQ Option, execute models, or send orders. It only builds a signed HTTPS
request and verifies a supplied request at the receiver boundary. The caller
must obtain a >=32-byte HMAC key from a secret manager and pass it in memory.

Protocol v1: fixed POST path, TLS certificate/hostname verification, canonical
JSON, HMAC-SHA256 over method/path/key-id/body, authenticated issuer/audience,
source claim, snapshot hash, timestamp, expiry, and random nonce. Receiver use
requires a durable private SQLite replay ledger; any failure rejects the batch.
HMAC authenticates the configured key holder, not the upstream broker by itself.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import ssl
import stat
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (HTTPSHandler, HTTPRedirectHandler, ProxyHandler,
                            Request, build_opener)

from market_data_contract import (snapshot_id as contract_snapshot_id,
                                  validate_snapshot_envelope,
                                  validate_snapshot_freshness)

VERSION = 1
PATH = "/v16/candles/v1"
CONTENT_TYPE = "application/json"
DOMAIN = b"V16-KAGGLE-TRANSPORT/1\n"
MAX_BODY_BYTES = 4_000_000
MAX_SNAPSHOT_AGE = 180
MAX_CLOCK_SKEW_SECONDS = 90
MAX_TTL_SECONDS = 180
MAX_NONCES = 100_000
_KEY_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_IDENTITY = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_SIG = re.compile(r"^[0-9a-f]{64}$")


class TransportRejected(ValueError):
    """Sanitized fail-closed protocol error; contains no payload or secret."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _reject(code: str = "REQUEST_REJECTED") -> None:
    raise TransportRejected(code) from None


def _canonical_json(value: Any) -> bytes:
    try:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, OverflowError):
        _reject("INVALID_JSON_VALUE")
    if len(data) > MAX_BODY_BYTES:
        _reject("BODY_TOO_LARGE")
    return data


def _parse_json_strict(raw: bytes) -> dict[str, Any]:
    if type(raw) is not bytes or not raw or len(raw) > MAX_BODY_BYTES:
        _reject("BODY_SIZE_INVALID")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                           parse_constant=lambda _v: (_ for _ in ()).throw(ValueError("constant")))
    except (ValueError, UnicodeError, TypeError):
        _reject("BODY_INVALID_JSON")
    if type(value) is not dict:
        _reject("BODY_NOT_OBJECT")
    return value


def _key_bytes(key: bytes) -> bytes:
    if type(key) is not bytes or len(key) < 32 or len(key) > 128:
        _reject("HMAC_KEY_INVALID")
    return key


def _identity(value: Any, *, field: str) -> str:
    if type(value) is not str or not _IDENTITY.fullmatch(value):
        _reject(field + "_INVALID")
    return value


def _key_id(value: Any) -> str:
    if type(value) is not str or not _KEY_ID.fullmatch(value):
        _reject("KEY_ID_INVALID")
    return value


def _timestamp(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        _reject("TIMESTAMP_INVALID")
    return float(value)


def _snapshot_contract(snapshot: Any, *, now: float) -> str:
    if type(snapshot) is not dict:
        _reject("SNAPSHOT_INVALID")
    if (snapshot.get("read_only") is not True
            or snapshot.get("execution_allowed") is not False
            or snapshot.get("executor_enabled", False) is not False
            or snapshot.get("signal_actionable", False) is not False):
        _reject("SNAPSHOT_READONLY_GUARD_FAILED")
    # Preserve the repository's existing provider-neutral snapshot contract;
    # reject unbound, partial, contradictory, stale, or forming market data.
    try:
        envelope = validate_snapshot_envelope(snapshot)
        if envelope.get("ok") is not True:
            _reject("SNAPSHOT_CONTRACT_INVALID")
        symbols = snapshot["symbols"]
        for symbol_data in symbols.values():
            for frame_name in ("m1", "m5"):
                rows = symbol_data[frame_name]["candles"]
                for row in rows:
                    for field in ("timestamp", "open", "high", "low", "close", "volume"):
                        value = row.get(field) if type(row) is dict else None
                        if (type(value) not in (int, float)
                                or not math.isfinite(float(value))):
                            _reject("SNAPSHOT_CANDLE_INVALID")

        freshness = validate_snapshot_freshness(
            snapshot.get("symbols"), now=now, max_m1_age_seconds=120,
            max_m5_close_age_seconds=300, max_m1_skew_seconds=120,
            max_m5_skew_seconds=300, min_m5_closed=30)
        if freshness.get("ok") is not True:
            _reject("SNAPSHOT_STALE_OR_INCOMPLETE")
        # Normalize each timeframe through the existing strict OHLCV contract,
        # and reject absent/short arrays instead of treating metadata as proof.
        symbols = snapshot.get("symbols")
        for symbol, pair in symbols.items():
            for field, interval, minimum in (("m1", 60, 120), ("m5", 300, 30)):
                block = pair[field]
                rows = block.get("candles")
                if type(rows) is not list or len(rows) < minimum or len(rows) > 3000:
                    _reject("SNAPSHOT_CANDLE_COUNT_INVALID")
                # Exact `candles` shape expected by V16; enforce finite OHLCV,
                # timestamps and sequence rather than trusting source labels.
                from market_data_contract import normalize_and_validate
                normalized = normalize_and_validate(rows, symbol, interval)
                if len(normalized) != len(rows):
                    _reject("SNAPSHOT_CANDLE_COUNT_INVALID")
                prior = None
                for candle in normalized:
                    stamp = candle["timestamp"]
                    if stamp % interval or stamp + interval > now:
                        _reject("SNAPSHOT_CANDLE_NOT_CLOSED")
                    if prior is not None and stamp - prior != interval:
                        _reject("SNAPSHOT_CANDLE_GAP")
                    prior = stamp
        return contract_snapshot_id(snapshot)
    except TransportRejected:
        raise
    except Exception:
        _reject("SNAPSHOT_CONTRACT_INVALID")


def _message(key_id: str, body: bytes) -> bytes:
    return DOMAIN + b"POST\n" + PATH.encode("ascii") + b"\n" + key_id.encode("ascii") + b"\n" + body


def build_signed_request(snapshot: dict[str, Any], *, key: bytes, key_id: str,
                         issuer: str, audience: str, now: float | None = None,
                         ttl_seconds: int = MAX_TTL_SECONDS,
                         nonce: str | None = None) -> tuple[bytes, dict[str, str]]:
    """Serialize a validated snapshot with a fully authenticated envelope.

    Intended for deterministic offline tests and a future source adapter. `key`
    is supplied by the caller; this function never reads environment variables.
    """
    secret = _key_bytes(key)
    kid = _key_id(key_id)
    issuer = _identity(issuer, field="ISSUER")
    audience = _identity(audience, field="AUDIENCE")
    issued = time.time() if now is None else _timestamp(now)
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
        _reject("TTL_INVALID")
    # Snapshot timestamps are evaluated against caller's time for deterministic
    # tests; no source-provided clock is accepted as local time.
    sid = _snapshot_contract(snapshot, now=issued)
    token = secrets.token_urlsafe(24) if nonce is None else nonce
    if type(token) is not str or not _NONCE.fullmatch(token):
        _reject("NONCE_INVALID")
    envelope = {
        "version": VERSION,
        "issuer": issuer,
        "audience": audience,
        "issued_at": issued,
        "expires_at": issued + ttl_seconds,
        "nonce": token,
        "snapshot_id": sid,
        "provenance": {
            "source": issuer,
            "source_contract": "readonly_gateway_snapshot_batch",
            "read_only": True,
            "execution_allowed": False,
        },
        "snapshot": snapshot,
    }
    body = _canonical_json(envelope)
    signature = hmac.new(secret, _message(kid, body), hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": CONTENT_TYPE,
        "X-V16-Key-Id": kid,
        "X-V16-Signature": signature,
    }
    return body, headers


def _validate_endpoint(endpoint: str) -> str:
    if type(endpoint) is not str:
        _reject("ENDPOINT_INVALID")
    try:
        parts = urlsplit(endpoint)
        valid = (parts.scheme == "https" and bool(parts.hostname)
                 and parts.username is None and parts.password is None
                 and parts.path == PATH and not parts.query and not parts.fragment)
        # Reject control chars, embedded credentials, and alternate route shapes.
        if not valid or any(ord(ch) < 0x21 for ch in endpoint):
            _reject("ENDPOINT_MUST_BE_HTTPS_FIXED_PATH")
        _ = parts.port  # validate malformed/out-of-range ports
    except (ValueError, TypeError):
        _reject("ENDPOINT_INVALID")
    return endpoint


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _tls_context() -> ssl.SSLContext:
    # Do not inherit SSLKEYLOGFILE; use explicit system roots and hostname checks.
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
        if (context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname
                or context.keylog_filename is not None):
            _reject("TLS_CONFIGURATION_UNSAFE")
        return context
    except TransportRejected:
        raise
    except Exception:
        _reject("TLS_CONFIGURATION_UNAVAILABLE")


def post_signed_snapshot(endpoint: str, snapshot: dict[str, Any], *, key: bytes,
                         key_id: str, issuer: str, audience: str,
                         trusted_endpoint: str | None = None,
                         timeout_seconds: float = 10.0,
                         now: float | None = None) -> dict[str, Any]:
    """POST only to a fixed HTTPS endpoint; reject redirects and ambient proxies.

    This function is not invoked by this change. It returns only status codes,
    never response bodies, headers, exceptions, or key material.
    """
    url = _validate_endpoint(endpoint)
    # Trusted configuration must never be taken from an incoming request.
    if trusted_endpoint is None or url != _validate_endpoint(trusted_endpoint):
        _reject("DESTINATION_NOT_TRUSTED")
    if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 30):
        _reject("TIMEOUT_INVALID")
    body, headers = build_signed_request(snapshot, key=key, key_id=key_id,
                                         issuer=issuer, audience=audience, now=now)
    request = Request(url, data=body, headers=headers, method="POST")
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=_tls_context()), _NoRedirect())
    try:
        with opener.open(request, timeout=float(timeout_seconds)) as response:
            status = response.getcode()
            # Do not read/log response body; cap bytes consumed for resource safety.
            response.read(1024)
            if type(status) is not int or not 200 <= status < 300:
                _reject("REMOTE_HTTP_REJECTED")
            return {"ok": True, "http_status": status, "read_only": True,
                    "execution_allowed": False}
    except TransportRejected:
        raise
    except HTTPError as exc:
        _reject("REMOTE_HTTP_REJECTED")
    except (URLError, OSError, TimeoutError, ValueError):
        _reject("HTTPS_TRANSPORT_FAILED")


class SQLiteNonceLedger:
    """Durable replay ledger; database path must be private persistent storage.

    The instance owns no secret. Any filesystem, permission, concurrency, or
    capacity error fails closed. A notebook restart must retain this DB to keep
    replay protection across process restarts; otherwise do not enable delivery.
    """
    def __init__(self, path: str | Path, *, max_entries: int = MAX_NONCES):
        if type(max_entries) is not int or not 1 <= max_entries <= MAX_NONCES:
            _reject("LEDGER_CONFIGURATION_INVALID")
        self.path = Path(path)
        self.max_entries = max_entries
        try:
            if self.path.is_symlink() or (self.path.exists() and not self.path.is_file()):
                _reject("LEDGER_PATH_UNSAFE")
            if (not self.path.parent.is_dir() or self.path.parent.is_symlink()
                    or stat.S_IMODE(self.path.parent.stat().st_mode) & 0o077):
                _reject("LEDGER_PATH_UNAVAILABLE")
            if self.path.exists():
                mode = stat.S_IMODE(self.path.stat().st_mode)
                if mode & 0o077:
                    _reject("LEDGER_PERMISSIONS_UNSAFE")
            else:
                # Create private before SQLite opens it; fail on a concurrent
                # creator rather than accepting an unreviewed path or mode.
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(fd)
            db = self._connect()
            try:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("CREATE TABLE IF NOT EXISTS consumed_nonce ("
                           "issuer TEXT NOT NULL, audience TEXT NOT NULL, nonce TEXT NOT NULL, "
                           "issued_at REAL NOT NULL, PRIMARY KEY (issuer, audience, nonce))")
            finally:
                db.close()
            self.path.chmod(0o600)
        except TransportRejected:
            raise
        except Exception:
            _reject("LEDGER_UNAVAILABLE")

    def _connect(self):
        db = sqlite3.connect(str(self.path), timeout=2.0, isolation_level=None)
        db.execute("PRAGMA busy_timeout=2000")
        return db

    def claim(self, issuer: str, audience: str, nonce: str, *, now: float,
              retention_seconds: int = 300) -> None:
        db = None
        try:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM consumed_nonce WHERE issued_at < ?",
                       (now - retention_seconds,))
            duplicate = db.execute(
                "SELECT 1 FROM consumed_nonce WHERE issuer=? AND audience=? AND nonce=?",
                (issuer, audience, nonce)).fetchone()
            if duplicate:
                db.execute("ROLLBACK")
                _reject("REPLAY_DETECTED")
            count = db.execute("SELECT COUNT(*) FROM consumed_nonce").fetchone()[0]
            if count >= self.max_entries:
                db.execute("ROLLBACK")
                _reject("LEDGER_CAPACITY_REACHED")
            db.execute("INSERT INTO consumed_nonce(issuer,audience,nonce,issued_at) VALUES(?,?,?,?)",
                       (issuer, audience, nonce, now))
            db.execute("COMMIT")
        except sqlite3.IntegrityError:
            _reject("REPLAY_DETECTED")
        except TransportRejected:
            raise
        except Exception:
            _reject("LEDGER_UNAVAILABLE")
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    _reject("LEDGER_UNAVAILABLE")


def verify_signed_request(body: bytes, headers: dict[str, Any], *, key: bytes,
                          expected_key_id: str, expected_issuer: str,
                          expected_audience: str, ledger: SQLiteNonceLedger,
                          method: str = "POST", path: str = PATH,
                          now: float | None = None) -> dict[str, Any]:
    """Verify an already TLS-terminated request; caller must enforce HTTPS.

    The function intentionally does not act as an HTTP server or install a
    public endpoint. Header values and body are strictly bounded and sanitized.
    """
    secret = _key_bytes(key)
    kid = _key_id(expected_key_id)
    issuer_expected = _identity(expected_issuer, field="ISSUER")
    audience_expected = _identity(expected_audience, field="AUDIENCE")
    observed = time.time() if now is None else _timestamp(now)
    if method != "POST" or path != PATH:
        _reject("METHOD_OR_PATH_REJECTED")
    if type(body) is not bytes or not body or len(body) > MAX_BODY_BYTES:
        _reject("BODY_SIZE_INVALID")
    if type(headers) is not dict:
        _reject("HEADERS_INVALID")
    # Adapters must additionally reject repeated identical names before dict creation.
    if any(type(k) is not str for k in headers):
        _reject("HEADERS_INVALID")
    normalized_headers = {k.lower(): v for k, v in headers.items()}
    if len(normalized_headers) != len(headers):
        _reject("HEADERS_DUPLICATED")
    if (normalized_headers.get("content-type") != CONTENT_TYPE
            or normalized_headers.get("x-v16-key-id") != kid):
        _reject("AUTH_HEADERS_INVALID")
    signature = normalized_headers.get("x-v16-signature")
    if type(signature) is not str or not _SIG.fullmatch(signature):
        _reject("SIGNATURE_INVALID")
    # Authenticate the exact bytes before parsing any untrusted JSON.
    expected_sig = hmac.new(secret, _message(kid, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected_sig):
        _reject("SIGNATURE_MISMATCH")
    envelope = _parse_json_strict(body)
    required = {"version", "issuer", "audience", "issued_at", "expires_at",
                "nonce", "snapshot_id", "provenance", "snapshot"}
    if set(envelope) != required or type(envelope.get("version")) is not int or envelope["version"] != VERSION:
        _reject("ENVELOPE_SCHEMA_INVALID")
    issuer = _identity(envelope.get("issuer"), field="ISSUER")
    audience = _identity(envelope.get("audience"), field="AUDIENCE")
    if issuer != issuer_expected or audience != audience_expected:
        _reject("IDENTITY_MISMATCH")
    issued = _timestamp(envelope.get("issued_at"))
    expires = _timestamp(envelope.get("expires_at"))
    if (issued > observed + MAX_CLOCK_SKEW_SECONDS
            or observed - issued > MAX_CLOCK_SKEW_SECONDS
            or expires < observed or expires <= issued
            or expires - issued > MAX_TTL_SECONDS):
        _reject("REQUEST_EXPIRED_OR_NOT_FRESH")
    nonce = envelope.get("nonce")
    if type(nonce) is not str or not _NONCE.fullmatch(nonce):
        _reject("NONCE_INVALID")
    provenance = envelope.get("provenance")
    if (type(provenance) is not dict or set(provenance) != {
            "source", "source_contract", "read_only", "execution_allowed"}
            or provenance.get("source") != issuer
            or provenance.get("source_contract") != "readonly_gateway_snapshot_batch"
            or provenance.get("read_only") is not True
            or provenance.get("execution_allowed") is not False):
        _reject("PROVENANCE_INVALID")
    sid = _snapshot_contract(envelope.get("snapshot"), now=observed)
    if type(envelope.get("snapshot_id")) is not str or not hmac.compare_digest(sid, envelope["snapshot_id"]):
        _reject("SNAPSHOT_ID_MISMATCH")
    if type(ledger) is not SQLiteNonceLedger:
        _reject("REPLAY_LEDGER_REQUIRED")
    # Claim only after authenticity, freshness and full payload checks pass.
    ledger.claim(issuer, audience, nonce, now=observed)
    return {"ok": True, "issuer": issuer, "audience": audience,
            "snapshot_id": sid, "snapshot": envelope["snapshot"],
            "read_only": True, "execution_allowed": False}
