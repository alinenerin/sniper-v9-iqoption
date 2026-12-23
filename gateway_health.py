"""Shared liveness/readiness contract for the read-only gateway.

Existing fields keep their exact meaning for current consumers. When the
caller supplies a candle-health summary, it is added under ``candles`` and
``degraded`` flags a connected-but-not-delivering gateway (observed
2026-12-19: /health said connected/ready while every candle request came
back empty) without changing ``ready`` semantics.
"""


def connection_is_ready(connection):
    """Return whether the upstream connection is fully established."""
    return str((connection or {}).get("status", "")).strip().lower() == "connected"


def _with_candles(payload, connection, candles):
    if candles is not None:
        payload["candles"] = candles
        # Degraded means "not delivering fresh candles", whatever the
        # connection claims (2026-12-20: status=error/timeout with zero
        # fresh entries reported degraded=false, hiding the outage).
        payload["degraded"] = not candles.get("candles_fresh")
    return payload


def liveness_payload(connection, candles=None):
    """Describe process liveness independently of upstream availability."""
    connection = connection or {}
    return _with_candles({
        "status": connection.get("status", "unknown"),
        "liveness": "ok",
        "ready": connection_is_ready(connection),
        "connection": connection,
    }, connection, candles)


def readiness_payload(connection, candles=None):
    """Describe whether the service can currently serve upstream-backed work."""
    connection = connection or {}
    ready = connection_is_ready(connection)
    return _with_candles({
        "status": "connected" if ready else connection.get("status", "disconnected"),
        "ready": ready,
        "connection": connection,
    }, connection, candles)
