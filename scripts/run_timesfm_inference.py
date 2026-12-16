"""Run real TimesFM inference on Forex candles; cached/fallback is blocked.

Advisory module: even on unexpected errors it writes a blocked artifact
and exits 0, so a TimesFM failure never kills the read-only scan. Only
source == TIMESFM_REAL counts as inference_ok (fail-closed).
"""
import json
import sys
from pathlib import Path

# Make repository-root imports deterministic when executed as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.forecasting.google_timesfm_bridge import TimesFMBridge
from market_data_contract import snapshot_id

ARTIFACT = Path('reports/timesfm_inference.json')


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

        batch = TimesFMBridge().forecast_batch(histories, horizon=4)
        for symbol, item in batch.items():
            ok = item.get('source') == 'TIMESFM_REAL' and item.get('status') == 'inference_ok'
            results[symbol] = {
                'status': 'inference_ok' if ok else 'blocked',
                'reason': None if ok else (item.get('reason') or 'TIMESFM_REAL_WEIGHTS_NOT_USED'),
                'forecast': item,
                'samples': samples.get(symbol, item.get('samples', 0)),
            }
    except Exception as exc:
        # Advisory: never erase the artifact or crash the scan.
        reason = f'TIMESFM_RUNNER_FAILED:{type(exc).__name__}'
        symbols = list((market.get('symbols') or {}).keys()) if isinstance(market, dict) else []
        results = {symbol: {'status': 'blocked', 'reason': reason,
                            'forecast': None, 'samples': 0}
                   for symbol in symbols}
        print('timesfm_inference_blocked', reason)

    for item in results.values():
        item.setdefault('snapshot_id', market_snapshot_id)
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(json.dumps(
        {'status': 'ok', 'snapshot_id': market_snapshot_id,
         'components': results, 'read_only': True},
        ensure_ascii=False, indent=2) + '\n')
    print('timesfm_inference_complete', len(results))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
