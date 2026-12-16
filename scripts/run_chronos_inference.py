"""Run Chronos-2 inference on Forex candles (advisory shadow, read-only).

Espelha run_timesfm_inference.py: grava reports/chronos_inference.json e
sai 0 mesmo com componentes blocked, para nunca derrubar o scan. Só
source == CHRONOS2_REAL conta como inference_ok (fail-closed). O
Chronos-2 ainda NÃO entra no score/comitê — o artefato registra
direction/confidence/variation_pct para medir concordância depois.
"""
import json
import sys
from pathlib import Path

# Make repository-root imports deterministic when executed as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.forecasting.chronos_bridge import ChronosBridge
from market_data_contract import snapshot_id

ARTIFACT = Path('reports/chronos_inference.json')


def _prices(payload):
    if not isinstance(payload, dict):
        return []
    m1 = payload.get('m1')
    if isinstance(m1, dict):
        rows = m1.get('candles', [])
    elif isinstance(m1, list):
        rows = m1
    else:
        legacy = payload.get('candles')
        rows = legacy if isinstance(legacy, list) else (
            (legacy or {}).get('candles', []) if isinstance(legacy, dict) else [])
    prices = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get('close') is not None:
            try:
                prices.append(float(row['close']))
            except (TypeError, ValueError):
                continue
    return prices


def main():
    market = {}
    market_snapshot_id = None
    results = {}
    try:
        market = json.loads(Path('reports/market_data.json').read_text())
        market_snapshot_id = snapshot_id(market)
        histories = {}
        samples = {}
        for symbol, payload in (market.get('symbols') or {}).items():
            prices = _prices(payload)
            histories[symbol] = prices
            samples[symbol] = len(prices)

        batch = ChronosBridge().forecast_batch(histories, horizon=4)
        for symbol, item in batch.items():
            ok = item.get('source') == 'CHRONOS2_REAL' and item.get('status') == 'inference_ok'
            results[symbol] = {
                'status': 'inference_ok' if ok else 'blocked',
                'reason': None if ok else (item.get('reason') or 'CHRONOS2_REAL_WEIGHTS_NOT_USED'),
                'forecast': item,
                'samples': samples.get(symbol, item.get('samples', 0)),
            }
    except Exception as exc:
        # Advisory shadow: never erase the artifact or crash the scan.
        reason = f'CHRONOS_RUNNER_FAILED:{type(exc).__name__}'
        symbols = list((market.get('symbols') or {}).keys()) if isinstance(market, dict) else []
        results = {symbol: {'status': 'blocked', 'reason': reason,
                            'forecast': None, 'samples': 0}
                   for symbol in symbols}
        print('chronos_inference_blocked', reason)

    for item in results.values():
        item.setdefault('snapshot_id', market_snapshot_id)
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(json.dumps(
        {'status': 'ok', 'snapshot_id': market_snapshot_id,
         'role': 'advisory_shadow',
         'components': results, 'read_only': True,
         'execution_allowed': False},
        ensure_ascii=False, indent=2) + '\n')
    print('chronos_inference_complete', len(results))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
