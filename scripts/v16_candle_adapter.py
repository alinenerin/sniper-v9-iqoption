"""Bounded read-only invocation of the existing V16 analysis, not a trade signal.

No collection, credentials, orders, Telegram or fabricated provenance. Caller
supplies raw OHLCV snapshots and is responsible for proving their IQ origin.
The worker attempts snapshot-bound Darts, TimesFM and XGBoost artifacts;
FinBERT is blocked without verified fresh news. Final refresh is not supplied.
V16 vetoes apply. Never treat this as an actionable signal.
Linux x86-64 required for the worker's network denial.
"""
from __future__ import annotations

import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
MAX_ROWS = 5000
MAX_BYTES = 2_000_000

class ScanInputError(ValueError):
    pass


def _eurusd_weekly_break(previous, current, interval):
    """Narrow broker-bar boundary, in New York time (DST aware).

    This accepts only the observed EURUSD regular-market convention: last
    Friday M1 16:59, first Sunday M1 17:01. M5 uses the enclosing 16:55 and
    17:00 bars. It does not assert a general holiday/broker calendar; any
    different reopening, extra missing bar, or other instrument fails closed.
    """
    try:
        zone = ZoneInfo('America/New_York')
        a = datetime.fromtimestamp(previous, timezone.utc).astimezone(zone)
        b = datetime.fromtimestamp(current, timezone.utc).astimezone(zone)
        return (a.weekday() == 4 and b.weekday() == 6
                and (b.date() - a.date()).days == 2
                and (a.hour, a.minute, a.second, a.microsecond) ==
                    ((16, 59, 0, 0) if interval == 60 else (16, 55, 0, 0))
                and (b.hour, b.minute, b.second, b.microsecond) ==
                    ((17, 1, 0, 0) if interval == 60 else (17, 0, 0, 0)))
    except (ValueError, OverflowError, OSError, KeyError):
        return False


def _cross_validate(m1, m5):
    """Check real overlapping closed bars, without manufacturing aggregates."""
    parents = {row['timestamp']: row for row in m5}
    groups = {}
    for minute in m1:
        ts = minute['timestamp']
        start = ts - ts % 300
        # Only compare the independently supplied M5 range; M1 may be older.
        if not m5[0]['timestamp'] <= start <= m5[-1]['timestamp']:
            continue
        parent = parents.get(start)
        if parent is None:
            raise ScanInputError('M1_M5_MISSING_PARENT')
        if (minute['low'] < parent['low'] or minute['high'] > parent['high']
                or (ts == start and minute['open'] != parent['open'])
                or (ts == start + 240 and minute['close'] != parent['close'])):
            raise ScanInputError('M1_M5_MISMATCH')
        groups.setdefault(start, []).append(minute)
    complete = 0
    for start, minutes in groups.items():
        if len(minutes) == 5:
            complete += 1
            parent = parents[start]
            if (max(row['high'] for row in minutes) != parent['high']
                    or min(row['low'] for row in minutes) != parent['low']):
                raise ScanInputError('M1_M5_MISMATCH')
    if complete < 20:
        raise ScanInputError('M1_M5_INSUFFICIENT_OVERLAP')


def _validate(symbol, market, m1, m5, now):
    if not isinstance(symbol, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', symbol):
        raise ScanInputError('INVALID_SYMBOL')
    if market not in ('binary', 'otc'):
        raise ScanInputError('INVALID_MARKET')
    if (symbol.upper().endswith('-OTC')) != (market == 'otc'):
        raise ScanInputError('MARKET_SYMBOL_MISMATCH')
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now) or now <= 0:
        raise ScanInputError('INVALID_OBSERVATION_TIME')
    result = []
    for name, rows, interval, minimum, max_age in (
        ('M1', m1, 60, 1000, 90), ('M5', m5, 300, 25, 300)):
        if not isinstance(rows, list) or not minimum <= len(rows) <= MAX_ROWS:
            raise ScanInputError(name + '_COUNT')
        cleaned = []
        previous = None
        breaks = 0
        recent_run = 0
        for row in rows:
            if not isinstance(row, dict):
                raise ScanInputError(name + '_INVALID_ROW')
            # No interpolation, sorting, zero-volume defaults, or replacement prices.
            fields = ('timestamp', 'open', 'high', 'low', 'close', 'volume')
            if any(k not in row for k in fields):
                raise ScanInputError(name + '_MISSING_FIELD')
            values = {}
            for key in fields:
                value = row[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ScanInputError(name + '_INVALID_VALUE')
                values[key] = value
            ts = values['timestamp']
            if ts <= 0 or ts + interval > now:
                raise ScanInputError(name + '_NOT_CLOSED')
            if ts % interval:
                raise ScanInputError(name + '_UNALIGNED')
            if previous is not None and ts - previous != interval:
                if (symbol.upper() != 'EURUSD' or market != 'binary' or breaks
                        or not _eurusd_weekly_break(previous, ts, interval)):
                    raise ScanInputError(name + '_GAP_OR_ORDER')
                breaks += 1
                recent_run = 0
            recent_run += 1
            previous = ts
            o, h, l, c, v = (values[k] for k in ('open', 'high', 'low', 'close', 'volume'))
            if min(o, h, l, c) <= 0 or v < 0 or l > min(o, c) or h < max(o, c):
                raise ScanInputError(name + '_INVALID_OHLCV')
            cleaned.append(values)
        if now - (previous + interval) > max_age:
            raise ScanInputError(name + '_STALE')
        if recent_run < (500 if interval == 60 else 25):
            raise ScanInputError(name + '_RECENT_CONTINUITY')
        result.append(cleaned)
    _cross_validate(*result)
    return result


def _worker_interpreter():
    """Prefer the colocated isolated runtime that owns the real Darts install.

    The worker is still network-denied and gets the same resource limits. If
    that optional environment is absent, retain the invoking interpreter; its
    missing Darts dependency is then reported as blocked by the producer.
    """
    isolated = ROOT.parent / 'darts-real-isolated' / 'venv' / 'bin' / 'python'
    if isolated.is_file() and os.access(isolated, os.X_OK):
        return str(isolated)
    return sys.executable


def _run_worker(command, payload, cwd, env, timeout):
    # The worker can spawn model producers. Kill the entire isolated group on
    # timeout, not only its parent, so a timed-out scan cannot leave a producer
    # competing for memory/CPU with later scans. Network filters are unchanged.
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, cwd=cwd, env=env,
                            start_new_session=True)
    try:
        stdout, _ = proc.communicate(payload, timeout=timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout)


def analyze_candles(symbol, m1_candles, m5_candles, *, market='binary', timeout=60):
    """Analyze already-collected closed raw rows; returns non-actionable diagnostics.

    Each row must contain numeric timestamp (epoch seconds, candle OPEN time),
    open/high/low/close/volume. M1 >=1000 with 500 recent consecutive;
    M5 >=25 recent consecutive. Both must be fresh and cross-consistent.
    Only the exact EURUSD regular weekly bar boundary is exempted from
    older-history continuity, not from any Darts/entry gate downstream.
    Raises ScanInputError for invalid input, RuntimeError for worker failures.
    Does not verify the data's provider or perform final entry refresh.
    """
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 120:
        raise ScanInputError('INVALID_TIMEOUT')
    m1, m5 = _validate(symbol, market, m1_candles, m5_candles, time.time())
    payload = json.dumps({'symbol': symbol, 'market': market, 'm1': m1, 'm5': m5}, allow_nan=False).encode()
    if len(payload) > MAX_BYTES:
        raise ScanInputError('INPUT_TOO_LARGE')
    # A clean cwd prevents accidental ingestion of unrelated old report files.
    # It does not manufacture model artifacts for the snapshot.
    env = {'PATH': os.defpath, 'PYTHONDONTWRITEBYTECODE': '1', 'SNIPER_MODE': 'true',
           'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1'}
    try:
        with tempfile.TemporaryDirectory(prefix='v16-analysis-') as cwd:
            proc = _run_worker([_worker_interpreter(), '-I', '-B', str(Path(__file__).resolve()), '--worker'],
                               payload, cwd, env, timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('ANALYSIS_TIMEOUT') from exc
    if proc.returncode != 0 or len(proc.stdout) > MAX_BYTES:
        raise RuntimeError('ANALYSIS_WORKER_FAILED')
    try:
        result = json.loads(proc.stdout)
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError('ANALYSIS_INVALID_RESPONSE') from exc
    if not isinstance(result, dict) or not isinstance(result.get('analysis'), dict):
        raise RuntimeError('ANALYSIS_INVALID_RESPONSE')
    # Long-running inference must not return stale analysis inputs as fresh.
    _validate(symbol, market, m1, m5, time.time())
    return result


def _deny_network():
    """Deny sockets and io_uring in this worker, before importing analysis."""
    import ctypes
    import errno
    import platform
    if sys.platform != 'linux' or platform.machine() != 'x86_64':
        raise RuntimeError('NETWORK_DENIAL_UNAVAILABLE')
    class Filter(ctypes.Structure):
        _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte),
                    ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint)]
    class Program(ctypes.Structure):
        _fields_ = [('len', ctypes.c_ushort), ('filter', ctypes.POINTER(Filter))]
    ins = [Filter(0x20, 0, 0, 4), Filter(0x15, 1, 0, 0xc000003e),
           Filter(0x06, 0, 0, 0x80000000), Filter(0x20, 0, 0, 0),
           Filter(0x35, 0, 1, 0x40000000), Filter(0x06, 0, 0, 0x80000000)]
    for nr in (41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 288, 299, 307, 425, 426, 427):
        ins += [Filter(0x15, 0, 1, nr), Filter(0x06, 0, 0, 0x00050000 | errno.EPERM)]
    ins.append(Filter(0x06, 0, 0, 0x7fff0000))
    array = (Filter * len(ins))(*ins)
    program = Program(len(ins), array)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
        raise RuntimeError('NETWORK_DENIAL_FAILED')


def _worker():
    import resource
    # Keep protocol stdout distinct from incidental library prints.
    output = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.dup2(null, 2)
    os.close(null)
    resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    _deny_network()
    data = json.loads(sys.stdin.buffer.read(MAX_BYTES + 1))
    observed = time.time()
    m1, m5 = _validate(data['symbol'], data['market'], data['m1'], data['m5'], observed)
    sys.path.insert(0, str(ROOT))
    from datetime import datetime, timezone
    from core.sentiment_analysis import SentimentAnalysis
    # This analyst otherwise makes an HTTP request. Missing news is explicit.
    SentimentAnalysis.get_sentiment = staticmethod(lambda symbol='EURUSD':
        (None, {'status': 'blocked', 'reason': 'NEWS_NOT_COLLECTED'}))
    # Produce Darts from these exact validated rows inside the same private,
    # network-denied worker. A missing/broken producer leaves no artifact and
    # the existing SharedAI consumer's required-evidence veto remains active.
    # The bridge preserves the separate unknown-cooldown veto even for a
    # normal current native inference; it cannot authorize an entry.
    darts_diagnostic = None
    darts_stage = 'IMPORT'
    try:
        from scripts.v16_darts_snapshot_bridge import build_bundle_evidence
        from core.integrations.darts_readonly_cooldown import ReadonlyCooldown
        darts_stage = 'STATE'
        # A private local journal is shared by cooperating read-only workers.
        # It tracks only observations actually inferred, never snapshot replay.
        state = ReadonlyCooldown(Path.home() / '.v16-darts-readonly')
        darts_stage = 'BUILD'
        darts_artifact = build_bundle_evidence(data['symbol'], data['market'], m1, m5,
                                               readonly_cooldown=state)
        darts_stage = 'SERIALIZE'
        darts_payload = json.dumps(darts_artifact, allow_nan=False, separators=(',', ':'))
        darts_stage = 'PUBLISH_LOCAL'
        os.mkdir('reports', 0o700)
        fd = os.open('reports/darts_inference.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as report:
            report.write(darts_payload)
        darts_stage = 'PROJECT'
        item = darts_artifact['components'][data['symbol']]
        current = item.get('current_scan', item.get('scan', {}))
        training = item.get('training', {})
        darts_diagnostic = {'snapshot_id': darts_artifact['snapshot_id'],
                            'status': item['status'],
                            'native_inference_completed': (
                                training.get('status') == 'TRAINED' and training.get('darts') == 'trained'
                                and current.get('native_detector_inference') == 'completed'
                                and current.get('inference_engine') == 'darts_native_and_statistical')}
        # Only fixed producer diagnostics may cross this boundary.
        for field, allowed in {
            'training_diagnostic': {'DARTS_DEPENDENCY_UNAVAILABLE', 'INVALID_OHLC_RANGE',
                'INVALID_OHLC', 'INVALID_VOLUME', 'MISSING_VOLUME',
                'NON_CAUSAL_OR_GAPPED_TIMESTAMPS', 'INVALID_FEATURES',
                'NATIVE_TRAINING_NOT_COMPLETED', 'TRAINING_FAILED_OR_INVALID'},
            'training_failure_category': {'MEMORY', 'IMPORT', 'OS', 'DATA_OR_VALUE', 'OTHER'},
            'inference_failure_category': {'MEMORY', 'IMPORT', 'OS', 'DATA_OR_VALUE', 'OTHER'},
            'inference_diagnostic': {'SCAN_FAILED', 'INVALID_SCORE_TYPE',
                                     'INVALID_SCORE_VALUE', 'INVALID_SCAN_FIELDS'},
        }.items():
            value = item.get(field)
            if type(value) is str and value in allowed:
                darts_diagnostic[field] = value
    except Exception as exc:
        # Classify without forwarding exception strings, paths, or data. This
        # diagnostic never substitutes for the absent evidence or lifts vetoes.
        category = ('MEMORY' if isinstance(exc, MemoryError) else
                    'IMPORT' if isinstance(exc, ImportError) else
                    'OS' if isinstance(exc, OSError) else
                    'DATA_OR_VALUE' if isinstance(exc, (ValueError, TypeError)) else 'OTHER')
        darts_diagnostic = {'status': 'error', 'native_inference_completed': False,
                            'failure_stage': darts_stage, 'failure_category': category}
        # No exception text or stale report; absent/partial evidence fails shut.
        try:
            os.unlink('reports/darts_inference.json')
        except OSError:
            pass
    # Model producers run only on this validated bundle in private offline
    # children; absent weights/dependencies or news remain explicit blocks.
    model_diagnostics = None
    try:
        from scripts.v16_model_snapshot_bridge import produce_bundle_artifacts
        model_diagnostics = produce_bundle_artifacts(data['symbol'], data['market'], m1, m5)
    except Exception:
        # An incomplete producer must not leave a partially trusted artifact.
        for name in ('timesfm_inference.json', 'xgboost_inference.json', 'finbert_inference.json'):
            try:
                os.unlink('reports/' + name)
            except OSError:
                pass
    from scripts.generate_scan_report import _analyse
    analysis = _analyse(data['market'], data['symbol'], m1,
                        datetime.fromtimestamp(time.time(), timezone.utc), m5_candles=m5)
    # Do not override engine vetoes or synthesize model/timing evidence.
    result = {'mode': 'analysis_only', 'origin_verified': False,
              'final_refresh_supplied': False, 'signal_actionable': False,
              'execution_allowed': False, 'signals': [], 'analysis': analysis,
              'darts_producer_diagnostic': darts_diagnostic,
              'model_producer_diagnostics': model_diagnostics}
    encoded = json.dumps(result, allow_nan=False, default=str, separators=(',', ':')).encode()
    if len(encoded) > MAX_BYTES:
        raise RuntimeError('OUTPUT_TOO_LARGE')
    with os.fdopen(output, 'wb') as out:
        out.write(encoded)


if __name__ == '__main__' and sys.argv[1:] == ['--worker']:
    try:
        _worker()
    except Exception:
        sys.exit(1)
