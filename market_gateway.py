"""Gateway HTTP read-only IQ Option via mandatory Webshare proxy."""
from __future__ import annotations
import hmac, json, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from current_iq import IQOptionReadonly, connection_status
from gateway_health import liveness_payload, readiness_payload

SESSION = IQOptionReadonly()


def _balance_authorized(expected, supplied):
    return bool(expected) and hmac.compare_digest(str(supplied or ''), 'Bearer ' + expected)


def _allow_candle_cache(query):
    """Honor explicit cache bypasses without changing existing default callers."""
    cache = str((query.get('cache') or ['true'])[0]).strip().lower()
    fresh = str((query.get('fresh') or ['false'])[0]).strip().lower()
    return cache not in {'false', '0', 'no'} and fresh not in {'true', '1', 'yes'}


class Handler(BaseHTTPRequestHandler):
    def _send(self, payload, code=200):
        body=json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        parsed=urlparse(self.path)
        q=parse_qs(parsed.query)
        if parsed.path == '/api/account/balance':
            expected = os.getenv('IQ_BALANCE_READ_TOKEN', '')
            supplied = self.headers.get('Authorization', '')
            if not expected:
                self._send({'ok': False, 'error': 'BALANCE_QUERY_DISABLED', 'read_only': True}, 503); return
            if not _balance_authorized(expected, supplied):
                self._send({'ok': False, 'error': 'UNAUTHORIZED', 'read_only': True}, 401); return
            mode = str(q.get('mode', ['CURRENT'])[0]).strip().upper()
            if mode == 'CURRENT':
                result = SESSION.account_balance_readonly()
            elif mode in {'REAL', 'PRACTICE', 'TOURNAMENT'}:
                result = SESSION.account_balance_for_mode(mode)
            else:
                self._send({'ok': False, 'error': 'UNSUPPORTED_BALANCE_MODE',
                            'read_only': True, 'execution_allowed': False}, 400); return
            self._send(result, 200 if result.get('ok') else 503); return
        if parsed.path == '/health':
            s = connection_status()
            payload = liveness_payload(s, SESSION.candle_health())
            payload.update({'service':'iq-readonly-direct-gateway','mode':'analysis-only','executor_enabled':False,'source':'IQ_OPTION_DIRECT','gateway_version':'market-data-trace-v1'})
            self._send(payload, 200)
            return
        if parsed.path == '/ready':
            payload = readiness_payload(connection_status(), SESSION.candle_health())
            self._send(payload, 200 if payload['ready'] else 503)
            return
        if self.path.startswith('/api/market/collector'):
            self._send(SESSION.collector_status()); return
        if parsed.path == '/api/market/prewarm':
            raw = q.get('pairs', ['EURUSD,GBPUSD,USDJPY,AUDUSD,USDCAD,USDCHF,NZDUSD,EURGBP,EURJPY,GBPJPY'])[0]
            result = SESSION.start_warm_collector([s.strip() for s in raw.replace(' ', ',').split(',') if s.strip()])
            code = 200 if result.get('status') not in ('blocked', 'busy') else 409
            self._send(result, code); return
        if parsed.path == '/api/market/warm_snapshot':
            raw = q.get('pairs', ['EURUSD,GBPUSD,USDJPY,AUDUSD,USDCAD,USDCHF,NZDUSD,EURGBP,EURJPY,GBPJPY'])[0]
            result = SESSION.warm_snapshot_batch([s.strip() for s in raw.replace(' ', ',').split(',') if s.strip()])
            self._send(result, 200); return
        if self.path.startswith('/api/market/macro'):
            # Keep macro isolated from candle boot; use the fixed TradingView
            # source directly so this route works even on a minimal gateway image.
            try:
                import json as _json
                from datetime import datetime, timezone
                from urllib.request import Request, urlopen
                body={'symbols':{'tickers':['TVC:DXY','CBOE:VIX'],'query':{'types':[]}},'columns':['close','change']}
                req=Request('https://scanner.tradingview.com/america/scan', data=_json.dumps(body).encode(), headers={'Content-Type':'application/json','User-Agent':'BinaryQuantX/1.0'})
                with urlopen(req, timeout=30) as response: payload=_json.load(response)
                rows={row.get('s'):row.get('d',[]) for row in payload.get('data',[])}
                symbols={}
                for name,ticker in (('dxy','TVC:DXY'),('vix','CBOE:VIX')):
                    values=rows.get(ticker,[]); value=values[0] if values else None
                    symbols[name]={'ticker':ticker,'value':value,'change_pct':values[1] if len(values)>1 else None,'status':'ok' if value is not None else 'blocked'}
                self._send({'ok':all(x['status']=='ok' for x in symbols.values()),'source':'TradingView','symbols':symbols,'read_only':True,'fetched_at_utc':datetime.now(timezone.utc).isoformat()})
            except Exception as exc:
                self._send({'ok':False,'source':'TradingView','read_only':True,'reason':'TRADINGVIEW_MACRO_UNAVAILABLE:'+type(exc).__name__})
            return
        if self.path.startswith('/api/market/candles'):
            symbol=q.get('symbol',['EURUSD'])[0]; interval=int(q.get('interval',['60'])[0]); count=int(q.get('count',['300'])[0])
            market_type=q.get('market_type',[None])[0]
            if market_type is None:
                market_type='OTC' if str(symbol).upper().endswith('-OTC') else 'REAL'
            payload=SESSION.candles(symbol,interval,count,market_type,allow_cache=_allow_candle_cache(q))
            payload['cache_used'] = bool(payload.get('cache_hit'))
            payload['fresh'] = payload.get('status') == 'OK' and payload.get('freshness_status') == 'PASS'
            payload['stale'] = not payload['fresh']
            self._send(payload); return
        if self.path.startswith('/api/market/trace'):
            request_id = q.get('request_id', [None])[0]
            trace = SESSION.request_trace()
            if request_id:
                trace = [item for item in trace if item.get('request_id') == request_id]
            self._send({'status':'OK','read_only':True,'request_id':request_id,'trace':trace}); return
        if self.path.startswith('/api/market/payout'):
            self._send(SESSION.payout(q.get('symbol',['EURUSD'])[0], q.get('instrument',['binary'])[0])); return
        if self.path.startswith('/api/market/assets'):
            self._send(SESSION.assets(q.get('instrument',['all'])[0])); return
        if self.path.startswith('/api/market/stream'):
            self._send(SESSION.realtime_candles(q.get('symbol',['EURUSD'])[0], int(q.get('interval',['60'])[0]), int(q.get('maxdict',['20'])[0]))); return
        if self.path.startswith('/api/market/digital/strike'):
            self._send(SESSION.digital_strike(q.get('symbol',['EURUSD'])[0], int(q.get('duration',['60'])[0]))); return
        if self.path.startswith('/api/market/commission'):
            self._send(SESSION.commission(q.get('instrument',['binary'])[0])); return
        if self.path.startswith('/api/market/snapshot_batch'):
            symbols=q.get('pairs', q.get('symbols',['EURUSD']))[0].split(','); self._send(SESSION.snapshot_batch([s.strip() for s in symbols if s.strip()])); return
        if self.path.startswith('/api/market/snapshot'):
            self._send(SESSION.snapshot(q.get('symbol',['EURUSD'])[0], int(q.get('interval',['60'])[0]))); return
        self._send({'error':'NOT_FOUND','execution_allowed':False},404)
    def log_message(self,*args): pass

if __name__ == '__main__':
    port=int(os.getenv('PORT','8080')); ThreadingHTTPServer(('0.0.0.0',port),Handler).serve_forever()
