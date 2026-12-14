"""Offline model runners for an already validated V16 M1/M5 bundle.

The source hash is identity, not provider authentication. The original model
scripts run in fresh private directories with inherited and independently
installed socket denial, no credentials and no old artifacts. Only genuine
same-source inference is rebound to the exact V16 bundle; all failures remain
blocked. FinBERT is not run without fresh, verified news.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from market_data_contract import snapshot_id
from scripts.v16_candle_adapter import _validate

ROOT = Path(__file__).resolve().parents[1]
RUNNERS = {
    'timesfm': ('run_timesfm_inference.py', 'timesfm_inference.json'),
    'xgboost': ('train_xgboost_inference.py', 'xgboost_inference.json'),
}
ARTIFACT_NAMES = tuple(spec[1] for spec in RUNNERS.values()) + ('finbert_inference.json',)
MAX_REPORT = 2_000_000


def _run_model(name, source, source_id, symbol, timeout):
    runner, report_name = RUNNERS[name]
    # Child installs its own network denial before importing or running a model.
    launcher = ("import runpy,sys; sys.path.insert(0,sys.argv[1]); "
                "from scripts.v16_candle_adapter import _deny_network; "
                "_deny_network(); runpy.run_path(sys.argv[2],run_name='__main__')")
    env = {'PATH': os.defpath, 'PYTHONDONTWRITEBYTECODE': '1',
           'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
           'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
    if name == 'timesfm':
        # Fixed installation path, never an inherited environment variable or
        # request-controlled path. The checkpoint must be staged separately.
        env['V16_TIMESFM_MODEL_DIR'] = str(ROOT / 'model_weights' / 'timesfm-2.5-200m-pytorch')
    with tempfile.TemporaryDirectory(prefix='v16-model-') as tmp:
        report_dir = Path(tmp) / 'reports'
        report_dir.mkdir(mode=0o700)
        source_path = report_dir / 'market_data.json'
        source_path.write_text(json.dumps(source, allow_nan=False, separators=(',', ':')), encoding='utf-8')
        try:
            proc = subprocess.run([sys.executable, '-I', '-B', '-c', launcher, str(ROOT),
                                   str(ROOT / 'scripts' / runner)], cwd=tmp, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return None, name.upper() + '_PRODUCER_TIMEOUT'
        if proc.returncode != 0:
            return None, name.upper() + '_PRODUCER_FAILED'
        try:
            path = report_dir / report_name
            if path.stat().st_size > MAX_REPORT or source_path.stat().st_size > MAX_REPORT:
                raise ValueError('too large')
            payload = json.loads(path.read_text(encoding='utf-8'))
            after = json.loads(source_path.read_text(encoding='utf-8'))
            if (snapshot_id(after) != source_id or snapshot_id(source) != source_id or
                    not isinstance(payload, dict) or payload.get('snapshot_id') != source_id or
                    payload.get('read_only') is not True or not isinstance(payload.get('components'), dict)):
                raise ValueError('identity mismatch')
            item = payload['components'].get(symbol)
            if not isinstance(item, dict):
                reason = payload.get('reason')
                if name == 'xgboost' and reason in {
                    'XGBOOST_DEPENDENCIES_UNAVAILABLE',
                    'XGBOOST_NO_CANDLE_TRAINING_DATA',
                    'XGBOOST_CHRONOLOGICAL_SPLIT_UNAVAILABLE',
                    'XGBOOST_INSUFFICIENT_CHRONOLOGICAL_TRAIN_HOLDOUT_DATA',
                }:
                    return None, reason
                return None, name.upper() + '_NO_SYMBOL_EVIDENCE'
            if item.get('snapshot_id') != source_id:
                raise ValueError('item identity mismatch')
            if item.get('status') != 'inference_ok':
                if name == 'timesfm' and item.get('diagnostic') in {
                    'TIMESFM_DEPENDENCIES_UNAVAILABLE', 'TIMESFM_2_5_API_UNAVAILABLE',
                    'TIMESFM_MODEL_LOAD_FAILED', 'TIMESFM_INFERENCE_FAILED',
                    'TIMESFM_LOCAL_WEIGHTS_UNAVAILABLE',
                }:
                    return None, item['diagnostic']
                return None, name.upper() + '_INFERENCE_BLOCKED'
            if payload.get('status') != 'ok':
                raise ValueError('root not successful')
            if name == 'timesfm':
                forecast = item.get('forecast')
                if not isinstance(forecast, dict) or forecast.get('source') != 'TIMESFM_REAL':
                    raise ValueError('not real timesfm')
                confidence = forecast.get('confidence')
                if (forecast.get('direction') not in ('UP', 'DOWN', 'NEUTRAL')
                        or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                        or not math.isfinite(confidence) or not 0 <= confidence <= 1):
                    raise ValueError('invalid timesfm forecast')
                # The existing directional fusion treats any nonmatching value
                # as an opposing vote, including NEUTRAL. Do not manufacture
                # a veto from an abstention.
                if forecast['direction'] == 'NEUTRAL':
                    return None, 'TIMESFM_NEUTRAL_NO_DIRECTION'
                # Project only the model contract; never forward arbitrary
                # producer text or fields through the analysis output.
                item = {'status': 'inference_ok', 'reason': None,
                        'snapshot_id': source_id,
                        'forecast': {'source': 'TIMESFM_REAL',
                                     'direction': forecast['direction'],
                                     'confidence': confidence}}
            else:
                p = item.get('probability_up')
                # The producer rounds probability to six decimals after choosing
                # direction from the unrounded value. At exactly 0.5 the true
                # side is ambiguous; never promote that rounding tie to a vote.
                direction = item.get('direction')
                if (isinstance(p, bool) or not isinstance(p, (int, float)) or not math.isfinite(p)
                        or not 0 <= p <= 1 or direction not in ('UP', 'DOWN')
                        or (p > .5 and direction != 'UP') or (p < .5 and direction != 'DOWN')):
                    raise ValueError('invalid prediction')
                if p == .5:
                    return None, 'XGBOOST_ROUNDED_DIRECTION_AMBIGUOUS'
            return item, None
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None, name.upper() + '_EVIDENCE_INVALID'


def produce_bundle_artifacts(symbol, market, m1, m5, *, reports_dir='reports', timeout_per_model=20):
    """Write diagnostics/artifacts in a private worker; never obtain news or data."""
    if (isinstance(timeout_per_model, bool) or not isinstance(timeout_per_model, (int, float))
            or not math.isfinite(timeout_per_model) or timeout_per_model <= 0):
        raise ValueError('MODEL_TIMEOUT_INVALID')
    m1, m5 = _validate(symbol, market, m1, m5, time.time())
    bundle = {'market': market, 'symbol': symbol, 'm1_candles': m1, 'm5_candles': m5}
    sid = snapshot_id(bundle)
    source = {'symbols': {symbol: {'m1': m1, 'm5': m5}}}
    source_id = snapshot_id(source)
    outdir = Path(reports_dir)
    outdir.mkdir(mode=0o700, exist_ok=True)
    paths = {filename: outdir / filename for filename in ARTIFACT_NAMES}
    # Refuse before invoking any model when prior output could be mistaken for
    # this run. Never truncate or clean a path that this call did not create.
    if any(path.exists() or path.is_symlink() for path in paths.values()):
        raise FileExistsError('MODEL_ARTIFACT_ALREADY_EXISTS')

    diagnostics = {}
    artifacts = {}
    for name in RUNNERS:
        item, reason = _run_model(name, source, source_id, symbol, timeout_per_model)
        # No candle mutation, no stale output after slow inference.
        _validate(symbol, market, m1, m5, time.time())
        if snapshot_id(bundle) != sid or snapshot_id(source) != source_id:
            raise ValueError('MODEL_BUNDLE_IDENTITY_CHANGED')
        if item is None:
            bound = {'status': 'blocked', 'reason': reason, 'snapshot_id': sid,
                     'source_snapshot_id': source_id}
        else:
            bound = dict(item, snapshot_id=sid, source_snapshot_id=source_id)
        provenance = {'origin': 'caller_supplied_validated_candles',
                      'origin_verified': False, 'snapshot_binding_verified': True,
                      'source_snapshot_id': source_id,
                      'm1_candle_count': len(m1), 'm5_candle_count': len(m5),
                      'm1_last_timestamp': m1[-1]['timestamp'],
                      'm5_last_timestamp': m5[-1]['timestamp']}
        artifacts[RUNNERS[name][1]] = {
            'status': 'ok' if item is not None else 'degraded',
            'snapshot_id': sid, 'source_snapshot_id': source_id,
            'binding': 'validated_bundle_actual_m1_m5', 'provenance': provenance,
            'components': {symbol: bound}, 'read_only': True, 'execution_allowed': False}
        diagnostics[name] = {'status': bound['status'], 'reason': reason, 'snapshot_id': sid}
    # The worker has network denial and receives only candles; it has no
    # authenticated collector endpoint. HMAC-sealed issuer claims alone do
    # not establish their provenance. Never treat them as verified news.
    # The selected ProsusAI/finbert weights separately carry a noncommercial
    # license; no rights clearance for this deployment has been established.
    # Keep both blockers visible without weakening the existing news gate.
    finbert = {'status': 'blocked', 'reason': 'NEWS_NOT_COLLECTED', 'snapshot_id': sid,
               'source_snapshot_id': source_id,
               'news_boundary': 'TRUSTED_COLLECTOR_CHANNEL_NOT_ESTABLISHED',
               'license_block': 'FINBERT_MODEL_LICENSE_RESTRICTED'}
    artifacts['finbert_inference.json'] = {
        'status': 'degraded', 'snapshot_id': sid, 'source_snapshot_id': source_id,
        'binding': 'validated_bundle_actual_m1_m5',
        'provenance': {'origin': 'caller_supplied_validated_candles',
                       'origin_verified': False, 'snapshot_binding_verified': True,
                       'source_snapshot_id': source_id,
                       'm1_candle_count': len(m1), 'm5_candle_count': len(m5),
                       'm1_last_timestamp': m1[-1]['timestamp'],
                       'm5_last_timestamp': m5[-1]['timestamp']},
        'components': {symbol: finbert}, 'read_only': True, 'execution_allowed': False}
    diagnostics['finbert'] = finbert

    # Publish only after every model outcome and gate has been assembled.
    # Exclusive creation plus rollback of our own files prevents a partial set
    # from looking like a complete fusion after a local write failure.
    created = []
    try:
        for filename in ARTIFACT_NAMES:
            path = paths[filename]
            with path.open('x', encoding='utf-8') as f:
                created.append(path)
                json.dump(artifacts[filename], f, allow_nan=False, separators=(',', ':'))
    except Exception:
        for path in reversed(created):
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return diagnostics
