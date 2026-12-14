"""Validated, read-only V16 analysis projection for already-collected candles.

No fetching, network, trade execution or publication. The adapter attempts a
snapshot-bound Darts artifact in its network-denied worker and runs V16 there.
This wrapper does not certify candle provenance or make an actionable signal.
"""
from __future__ import annotations

import math
import re
import time
from market_data_contract import snapshot_id
from scripts.v16_candle_adapter import ScanInputError, _validate, analyze_candles


class AnalysisContractError(RuntimeError):
    """Response did not satisfy the diagnostic-only output contract."""


def _require(condition):
    if not condition:
        raise AnalysisContractError('ANALYSIS_CONTRACT_INVALID')


def _safe_reason(value):
    # Never expose library exception messages, paths or upstream material.
    if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', value):
        return value
    return None


def project_analysis(result, *, symbol, market, expected_snapshot=None, require_live_committee=False):
    """Return only vetted diagnostics, not scores, directions, or raw data.

    A successful wrapper response is not itself proof the engine ran: blocked
    analyses are reported separately. Component success requires same-snapshot
    specialist evidence and, for SMC/VSA, actual inclusion in score fusion.
    """
    _require(type(result) is dict and result.get('mode') == 'analysis_only')
    _require(result.get('origin_verified') is False and result.get('final_refresh_supplied') is False)
    _require(result.get('signal_actionable') is False and result.get('execution_allowed') is False)
    _require(result.get('signals') == [] and type(result.get('signals')) is list)
    a = result.get('analysis')
    _require(type(a) is dict and a.get('market') == market and a.get('symbol') == symbol)
    _require(a.get('read_only') is True and a.get('execution_allowed') is False and a.get('executor_enabled') is False)
    status = a.get('status')
    _require(status in ('inference_ok', 'blocked'))
    base = {'status': 'analysis_blocked' if status == 'blocked' else 'analysis_partial',
            'symbol': symbol, 'market': market, 'analysis_performed': status == 'inference_ok',
            'origin_verified': False, 'final_refresh_supplied': False,
            'signal_actionable': False, 'execution_allowed': False, 'signals': []}
    if status == 'blocked':
        base['reason'] = _safe_reason(a.get('reason')) or 'ANALYSIS_BLOCKED'
        return base
    _require(a.get('approved') is False)
    _require(type(a.get('vetoes')) is list and len(a['vetoes']) > 0)
    components = a.get('components')
    committee = a.get('specialist_committee')
    fusion = a.get('score_fusion')
    _require(type(components) is dict and type(committee) is dict and type(fusion) is dict)
    _require(committee.get('symbol') == symbol and committee.get('timeframe') == 'M1+M5')
    snapshot = committee.get('snapshot_id')
    _require(type(snapshot) is str and re.fullmatch(r'[0-9a-f]{24,64}', snapshot) is not None)
    if expected_snapshot is not None:
        _require(type(expected_snapshot) is str and snapshot == expected_snapshot)
    # Native inference is diagnostic, distinct from evidence clearance and
    # score-fusion participation. In particular a normal inference under an
    # unknown cooldown must remain blocked in the component and the decision.
    diagnostic = result.get('darts_producer_diagnostic')
    if (type(diagnostic) is dict and diagnostic.get('snapshot_id') == snapshot
            and diagnostic.get('status') in ('blocked', 'inference_ok', 'error', 'insufficient-data')
            and type(diagnostic.get('native_inference_completed')) is bool
            and (not diagnostic['native_inference_completed'] or diagnostic['status'] in ('blocked', 'inference_ok'))):
        base['darts_producer_diagnostic'] = {'status': diagnostic['status'],
            'native_inference_completed': diagnostic['native_inference_completed']}
        for field, allowed in {
            'inference_diagnostic': {'SCAN_FAILED', 'INVALID_SCORE_TYPE', 'INVALID_SCORE_VALUE', 'INVALID_SCAN_FIELDS'},
            'inference_failure_category': {'MEMORY', 'IMPORT', 'OS', 'DATA_OR_VALUE', 'OTHER'},
        }.items():
            value = diagnostic.get(field)
            if type(value) is str and value in allowed:
                base['darts_producer_diagnostic'][field] = value
    reports = committee.get('reports')
    _require(type(reports) is dict)
    # The production wrapper requires the explicit live specialist contract.
    # Direct projection remains compatible with legacy diagnostic fixtures.
    live_committee = committee.get('contract_version') == '1.0'
    _require(not require_live_committee or live_committee)
    _require(not live_committee or (
        committee.get('status') == 'inference_ok'
        and committee.get('mode') == 'shadow_read_only'
        and committee.get('read_only') is True
        and committee.get('execution_allowed') is False
        and committee.get('decision_impact') == 'consultative_only'
    ))
    expected_roles = {
        'smc': ('structure_liquidity', 'fused'),
        'vsa': ('volume_pressure', 'fused'),
        'darts': ('anomaly_detection', 'safety'),
        'timesfm': ('forecast', 'fused'),
        'xgboost': ('probability', 'fused'),
        'finbert': ('news_sentiment', 'advisory'),
    }
    summary = {}
    for name in ('smc', 'vsa', 'darts', 'timesfm', 'xgboost', 'finbert'):
        item = components.get(name)
        report = reports.get(name)
        _require(type(item) is dict and type(report) is dict)
        _require(item.get('read_only') is True and report.get('read_only') is True and report.get('execution_allowed') is False)
        role_ok = True
        if require_live_committee:
            role, authority = expected_roles[name]
            expected_state = ('executed_and_fused' if authority in ('fused', 'safety')
                              and report.get('status') == 'inference_ok'
                              else 'executed_advisory_only' if authority == 'advisory'
                              and report.get('status') == 'inference_ok'
                              else 'declared_or_blocked')
            role_ok = (report.get('contract_version') == '1.0'
                       and report.get('symbol') == symbol
                       and report.get('role') == role and report.get('authority') == authority
                       and report.get('state') == expected_state)
        # Success is deliberately stricter than the local component's status.
        inference_verified = (role_ok and item.get('status') == 'inference_ok'
                              and item.get('snapshot_id') == snapshot
                              and report.get('status') == 'inference_ok'
                              and report.get('snapshot_id') == snapshot
                              and report.get('expected_snapshot_id') == snapshot)
        requires_fusion = name in ('smc', 'vsa', 'darts', 'timesfm', 'xgboost')
        part = fusion.get(name)
        fused = type(part) is dict and part.get('status') == 'inference_ok'
        proven = inference_verified and (not requires_fusion or fused)
        summary[name] = {'status': 'executed' if proven else 'unavailable_or_unverified',
                         'inference_status': 'verified' if inference_verified else 'unavailable_or_unverified',
                         'snapshot_id': snapshot,
                         'component_snapshot_matched': item.get('snapshot_id') == snapshot,
                         'specialist_snapshot_matched': (report.get('snapshot_id') == snapshot
                                                         and report.get('expected_snapshot_id') == snapshot),
                         'fusion_status_ok': (type(fusion.get(name)) is dict and
                                              fusion[name].get('status') == 'inference_ok')}
        if not proven:
            veto = fusion.get('darts_safety')
            if inference_verified and requires_fusion and not fused:
                summary[name]['reason'] = ('DARTS_HARD_VETO' if type(veto) is dict
                                           and veto.get('status') == 'hard_veto'
                                           else 'FUSION_NOT_APPLIED')
            else:
                summary[name]['reason'] = _safe_reason(item.get('reason')) or 'EVIDENCE_NOT_VERIFIED'
    m5 = a.get('m5_confirmation')
    _require(type(m5) is dict and m5.get('status') == 'blocked' and m5.get('confirmed') is False)
    _require(m5.get('execution_allowed') is False and m5.get('read_only') is True)
    if m5.get('analysis_snapshot_id') is not None:
        _require(m5.get('analysis_snapshot_id') == snapshot)
    if m5.get('snapshot_id') is not None:
        _require(type(m5.get('snapshot_id')) is str
                 and re.fullmatch(r'[0-9a-f]{24,64}', m5['snapshot_id']) is not None)
    vote_evidence = a.get('m5_vote_evidence')
    if require_live_committee:
        _require(type(vote_evidence) is dict)
    if vote_evidence is not None:
        _require(type(vote_evidence) is dict
                 and vote_evidence.get('snapshot_id') == snapshot
                 and vote_evidence.get('read_only') is True
                 and vote_evidence.get('execution_allowed') is False)
        if require_live_committee:
            age = vote_evidence.get('closed_candle_age_seconds')
            _require(vote_evidence.get('source') == 'market_data.json:m5_candles'
                     and not isinstance(age, bool) and isinstance(age, (int, float))
                     and math.isfinite(age) and 0 <= age <= 300)
    base['components'] = summary
    base['snapshot_id'] = snapshot
    # The content hash proves bundle identity only, not IQ Option/provider origin.
    base['provenance_status'] = 'snapshot_bound_provider_unverified'
    base['final_m5_status'] = 'blocked'
    base['final_m5_reason'] = _safe_reason(m5.get('reason')) or 'FINAL_M5_UNVERIFIED'
    return base


def analyze_validated_candles(symbol, m1_candles, m5_candles, *, market='binary', timeout=60, expected_snapshot=None):
    """Run the real engine and bind its projection to these exact M1/M5 rows."""
    bundle = {'market': market, 'symbol': symbol,
              'm1_candles': m1_candles, 'm5_candles': m5_candles}
    input_snapshot = snapshot_id(bundle)
    if expected_snapshot is not None and expected_snapshot != input_snapshot:
        raise AnalysisContractError('ANALYSIS_CONTRACT_INVALID')
    try:
        clean_m1, clean_m5 = _validate(symbol, market, m1_candles, m5_candles, time.time())
    except ScanInputError as exc:
        raise AnalysisContractError('ANALYSIS_CONTRACT_INVALID') from exc
    validated_bundle = {'market': market, 'symbol': symbol,
                        'm1_candles': clean_m1, 'm5_candles': clean_m5}
    validated_snapshot = snapshot_id(validated_bundle)
    result = analyze_candles(symbol, m1_candles, m5_candles, market=market, timeout=timeout)
    if snapshot_id(bundle) != input_snapshot:
        raise AnalysisContractError('ANALYSIS_CONTRACT_INVALID')
    return project_analysis(result, symbol=symbol, market=market,
                            expected_snapshot=validated_snapshot,
                            require_live_committee=True)


def analyze_gateway_snapshot(symbol='EURUSD', *, market='binary', collection_timeout=180, analysis_timeout=120):
    """Collect closed bars through the existing public read-only gateway, then analyze.

    Gateway and engine validate independently. The consumer still cannot treat
    this as proof of account connection, final timing, or signal authorization.
    """
    from public_gateway_candles import get_closed_candles
    m1 = get_closed_candles(symbol, 60, 1000, timeout=collection_timeout)
    m5 = get_closed_candles(symbol, 300, 202, timeout=collection_timeout)
    return analyze_validated_candles(symbol, m1['candles'], m5['candles'],
                                     market=market, timeout=analysis_timeout)
