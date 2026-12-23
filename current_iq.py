"""Persistent read-only IQ Option session used by the Render-hosted market gateway."""
import logging
import os
import time
import threading
import uuid
from datetime import datetime, timezone
from market_data_contract import aggregate_m1_to_m3, validate_candles, closed_candles, MINIMUMS, TIMEFRAME_NAMES
from live_stream_cache import (LIVE_STREAM_SOURCE, assess_pair, merge_rows,
                               pair_payload, require_active_subscriptions)
from gateway_memory import (ALL_SYMBOLS as _MEMORY_SYMBOLS, SEED_COUNTS,
                            CandleMemory)

_LOG = logging.getLogger("iqoption_connection")

# The legacy SDK keeps the provider active-id registry in this module-level
# mapping. It is intentionally read-only here: refreshes are performed only
# through the SDK's official binary/turbo init mechanism.
import iqoptionapi.constants as OP_code
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

_client = None
_state = {'status': 'starting', 'reason': None, 'connected_at': None}
_lock = threading.RLock()
_start_once = False
_patched = False
_reconnect_lock = threading.Lock()
_provider_lock = threading.Lock()
_session_id = None
_reconnect_attempts = 0
_watchdog_started = False
_candle_cache = {}
_memory = CandleMemory(_candle_cache)
_memory_collector_started = False
_memory_collector_generation = 0
_memory_collector_heartbeat = None
# Consecutive provider fetches that returned no candles at all while the
# session claimed to be connected. A long streak means the SDK session is
# silently dead (2026-12-19 EMPTY_RESPONSE episode): reconnect instead of
# answering empty forever.
_empty_response_streak = 0
_last_empty_reconnect_at = 0.0
# Empty provider responses under load are usually rate pressure, not a
# dead session: reconnecting makes it worse (2026-12-23: 21 reconnects
# while memory entries starved). Only a long empty streak reconnects.
EMPTY_RESPONSE_RECONNECT_THRESHOLD = 24
EMPTY_RESPONSE_RECONNECT_COOLDOWN = 600.0
# Reconnect supervision (2026-12-20): a hung api.connect() used to occupy
# the single SDK worker forever, so every watchdog reconnect instantly
# returned IQ_OPTION_CONNECT_TIMEOUT and only a process restart recovered.
# Connect now runs on its own thread per attempt with a generation token:
# a timed-out attempt is abandoned (its late result is ignored) and the
# next attempt, after bounded backoff, uses a fresh client.
_connect_generation = 0
_connect_in_flight = False
_reconnect_failures = 0
_next_reconnect_at = 0.0
RECONNECT_BACKOFF_BASE = 20.0
RECONNECT_BACKOFF_CAP = 300.0
CONNECT_TIMEOUT_SECONDS = 30.0


def _reconnect_backoff_delay(failures):
    return min(RECONNECT_BACKOFF_CAP,
               RECONNECT_BACKOFF_BASE * (2 ** max(0, int(failures) - 1)))
_collector_started = False
_stream_diag = {'started_at': None, 'discovery': {}, 'subscribed': {}, 'updated': {}, 'errors': {}, 'collector_error': None, 'polls': 0}
_REAL_FX_SYMBOLS = ['EURUSD', 'GBPUSD', 'USDJPY', 'AUDUSD', 'USDCAD', 'USDCHF', 'NZDUSD', 'EURGBP', 'EURJPY', 'GBPJPY']
_warm_thread = None
_warm_updates = {}
_warm_assets = []
_warm_payouts = {}
_warm_state = {'status': 'idle', 'symbols': [], 'market_type': None, 'started_at': None,
               'seeded_symbols': [], 'ready_symbols': [], 'errors': {}, 'updated': {},
               'read_only': True, 'execution_allowed': False}
_request_trace = []
_TRACE_LIMIT = 500
# The legacy IQ Option SDK owns one websocket-backed client. Never create a new
# worker for each timeout: a timed-out call may still be running in Python.
# Keep one single-flight executor and refuse overlap until the SDK call returns.
_sdk_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='iqoption-sdk')
_sdk_call_guard = threading.Lock()
_sdk_active_future = None
_sdk_active_method = None
_sdk_last_timeout_at = None

def _trace(entry):
    with _lock:
        _request_trace.append(entry)
        del _request_trace[:-_TRACE_LIMIT]

_FX_CODES = {'USD','EUR','GBP','JPY','AUD','NZD','CAD','CHF','NOK','SEK','SGD','HKD','ZAR','TRY','MXN','PLN','BRL','INR','THB','CNH','CNY','DKK','HUF','CZK','ILS','AED','SAR','ARS','CLP','COP','PEN','NGN','PHP','IDR','MYR','VND','BDT','BOB','DOP'}
def _is_fx_otc(symbol):
    name = str(symbol).upper().replace('_OTC','-OTC')
    base = name[:-4] if name.endswith('-OTC') else name
    return name.endswith('-OTC') and len(base) == 6 and base[:3] in _FX_CODES and base[3:] in _FX_CODES



def _bounded_call(fn, *args, timeout=8):
    """Run one SDK operation at a time; a timeout never spawns an overlapping call.

    Python cannot stop a running thread. The previous per-call executor returned
    on timeout and left its SDK operation alive while the next request created a
    second worker against the same websocket. A persistent single worker plus a
    non-queuing gate keeps the IQ SDK session serialized even after timeouts.
    """
    global _sdk_active_future, _sdk_active_method, _sdk_last_timeout_at
    with _sdk_call_guard:
        if _sdk_active_future is not None and not _sdk_active_future.done():
            return None
        method = getattr(fn, '__name__', type(fn).__name__)
        future = _sdk_executor.submit(fn, *args)
        _sdk_active_future = future
        _sdk_active_method = method
    try:
        return future.result(timeout=max(0.01, float(timeout)))
    except FutureTimeout:
        with _sdk_call_guard:
            _sdk_last_timeout_at = time.time()
        return None
    except Exception:
        # SDK websocket calls may raise on partial/None IQ responses; callers
        # must be able to use their fallback parser instead of aborting.
        return None

def _reset_sdk_executor():
    """Abandon a possibly hung SDK worker after a reconnect.

    A timed-out SDK call cannot be killed; if it never returns it would
    block every later call on the single-flight executor, including calls
    on the brand-new client. Swapping in a fresh executor lets the new
    session work; the old worker stays bound to the retired client object
    and its result is discarded. Reconnect backoff bounds how often this
    can happen.
    """
    global _sdk_executor, _sdk_active_future, _sdk_active_method
    with _sdk_call_guard:
        old = _sdk_executor
        _sdk_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='iqoption-sdk')
        _sdk_active_future = None
        _sdk_active_method = None
    try:
        old.shutdown(wait=False)
    except Exception:
        pass


def _queue_candle_stream_subscription(client, symbol, interval, maxdict=120):
    """Queue a candle subscription without waiting synchronously for a candle event.

    The upstream SDK's start_candles_stream() performs another blocking history
    fetch and then waits up to 20 seconds for a websocket event. Calling it from
    this gateway's single-flight worker with an 8-second timeout poisoned the
    worker and made every subsequent symbol look unsubscribed. Historical
    seeding is already done separately, so only initialize the stream buffers
    and send the provider subscription here; readiness is granted later only
    after an actual candle-generated event and fresh candles arrive.
    """
    stable = client
    provider_api = getattr(stable, 'api', None)
    active_id = OP_code.ACTIVES.get(symbol)
    if provider_api is None or active_id is None:
        return False
    api = provider_api
    interval = int(interval)
    api.real_time_candles_maxdict_table[symbol][interval] = int(maxdict)
    api.candle_generated_check[symbol][interval] = {}
    subscription = f'{symbol},{interval}'
    if subscription not in stable.subscribe_candle:
        stable.subscribe_candle.append(subscription)
    api.subscribe(active_id, interval)
    return True


def _candle_stream_ack(client, symbol, interval):
    provider_api = getattr(client, 'api', None)
    if provider_api is None:
        return False
    try:
        return provider_api.candle_generated_check[symbol][int(interval)] is True
    except (KeyError, TypeError):
        return False


class IQOptionReadonly:
    def __init__(self):
        global _client, _start_once
        self.email = os.getenv('IQ_OPTION_EMAIL') or os.getenv('IQ_OPTION_USER') or os.getenv('IQ_USER', '')
        self.password = os.getenv('IQ_OPTION_PASSWORD') or os.getenv('IQ_PASS', '')
        self.balance_mode = os.getenv('IQ_OPTION_BALANCE_MODE') or os.getenv('BALANCE_MODE', 'PRACTICE')
        self.connected = False
        self.api = None
        with _lock:
            if _client is not None:
                self.api, self.connected = _client.api, bool(_client.api)
            if not _start_once:
                _start_once = True
                global _connect_generation, _connect_in_flight
                _connect_generation += 1
                _connect_in_flight = True
                threading.Thread(target=self._connect_worker,
                                 args=(_connect_generation,), daemon=True,
                                 name='iqoption-session').start()
            global _watchdog_started
            if not _watchdog_started:
                _watchdog_started = True
                threading.Thread(target=self._watchdog, daemon=True, name='iqoption-watchdog').start()

    def _watchdog(self):
        """Detect websocket drops even when no candle request is in flight."""
        while True:
            time.sleep(30)
            with _lock:
                api = self.api
                state = _state.get('status')
                connected = self.connected and state == 'connected'
            # A failed reconnect must not require a new HTTP request or a
            # process restart. Keep retrying with bounded backoff forever.
            if not connected:
                if state in ('error', 'reconnecting'):
                    self._schedule_reconnect(_state.get('reason') or 'IQ_OPTION_RECONNECT_REQUIRED')
                continue
            if api is None:
                continue
            check = getattr(api, 'check_connect', None)
            if callable(check):
                alive = _bounded_call(check, timeout=8)
                # Some SDK versions return None when the check method has no
                # boolean result. Treat only an explicit False as a drop;
                # reconnecting on None repeatedly logs the account out.
                if alive is False:
                    self._schedule_reconnect('IQ_OPTION_WEBSOCKET_DROPPED', force=True)

    def _connect_worker(self, generation=None):
        """One connect attempt. Runs api.connect on its own thread so a
        hung login can be abandoned after the timeout instead of occupying
        the single SDK worker and blocking every later reconnect."""
        global _client, _state, _patched, _session_id
        global _connect_in_flight, _reconnect_failures, _next_reconnect_at
        global _empty_response_streak
        with _lock:
            if generation is None:
                generation = _connect_generation
            if self.api and self.connected:
                _connect_in_flight = False
                return
            if not self.email or not self.password:
                _state.update(status='error', reason='IQ_OPTION_CREDENTIALS_NOT_CONFIGURED')
                _connect_in_flight = False
                return
            _state.update(status='connecting', reason=None)
        try:
            from iqoptionapi.stable_api import IQ_Option
            import websocket  # noqa: F401  (SDK dependency, as before)
            # Direct IQ Option connection from the active read-only gateway is the supported production route.
            # Webshare is opt-in for controlled diagnostics and can never be selected silently.
            direct = os.getenv('ENABLE_WEBSHARE', 'false').lower() not in ('1', 'true', 'yes')
            host = os.getenv('WEBSHARE_HOST') or os.getenv('WEBSHARE_SOCKS_HOST', '')
            port = int(os.getenv('WEBSHARE_PORT') or os.getenv('WEBSHARE_SOCKS_PORT', '0'))
            user = os.getenv('WEBSHARE_USERNAME') or os.getenv('WEBSHARE_SOCKS_USERNAME', '')
            pwd = os.getenv('WEBSHARE_PASSWORD') or os.getenv('WEBSHARE_SOCKS_PASSWORD', '')
            if not direct and (not host or not port or not user or not pwd):
                self._connect_failed(generation, 'WEBSHARE_PROXY_NOT_CONFIGURED')
                return
            proxy_url = f'http://{user}:{pwd}@{host}:{port}' if not direct else None
            if not direct:
                for key in ('ALL_PROXY','all_proxy','HTTP_PROXY','HTTPS_PROXY','http_proxy','https_proxy'):
                    os.environ[key] = proxy_url
            # The SDK image is patched at build time; do not monkey-patch
            # WebSocketApp here (that caused recursive callback failures).
            api = IQ_Option(self.email, self.password)
            if not direct and hasattr(api, 'session'):
                api.session.proxies.update({'http': proxy_url, 'https': proxy_url})
            outcome = {}

            def _run_connect():
                try:
                    outcome['result'] = api.connect()
                except Exception as exc:  # surfaced as login failure below
                    outcome['error'] = exc

            connect_started = time.monotonic()
            _LOG.warning("IQ_SDK_CONNECT_START route=%s generation=%s",
                         "webshare" if not direct else "direct", generation)
            worker = threading.Thread(target=_run_connect, daemon=True,
                                      name='iqoption-connect')
            worker.start()
            worker.join(timeout=CONNECT_TIMEOUT_SECONDS)
            connect_elapsed = round(time.monotonic() - connect_started, 3)
            result = outcome.get('result')
            _LOG.warning("IQ_SDK_CONNECT_END elapsed_s=%s result_type=%s generation=%s",
                         connect_elapsed, type(result).__name__, generation)
            if worker.is_alive() or not isinstance(result, tuple):
                # Abandon this attempt: if the hung login ever returns, its
                # generation is stale and the result is ignored. Backoff
                # (set in _connect_failed) paces the next fresh attempt.
                self._connect_failed(generation, 'IQ_OPTION_CONNECT_TIMEOUT')
                return
            ok, reason = result
            if not ok:
                self._connect_failed(
                    generation, str(reason or 'IQ_OPTION_LOGIN_FAILED')[:180])
                return
            with _lock:
                if generation != _connect_generation:
                    return  # superseded attempt; ignore its session
                # Fresh data executor: a hung call on the retired client
                # must not block candles on this new session.
                _reset_sdk_executor()
                self.api, self.connected, _client = api, True, self
                _session_id = uuid.uuid4().hex
                _connect_in_flight = False
                _reconnect_failures = 0
                _next_reconnect_at = 0.0
                _empty_response_streak = 0
                _state.update(status='connected', reason=None,
                              connected_at=time.time())
                self._start_otc_collector()
                self._start_memory_collector()
            try:
                _bounded_call(api.change_balance, self.balance_mode, timeout=10)
            except Exception:
                pass
        except Exception as exc:
            self._connect_failed(generation, f'{type(exc).__name__}: {exc}'[:180])

    def _connect_failed(self, generation, reason):
        """Record a failed attempt and arm bounded backoff for the next."""
        global _connect_in_flight, _reconnect_failures, _next_reconnect_at
        with _lock:
            if generation != _connect_generation:
                return
            _connect_in_flight = False
            _reconnect_failures += 1
            delay = _reconnect_backoff_delay(_reconnect_failures)
            _next_reconnect_at = time.time() + delay
            _state.update(status='error', reason=reason)
        _LOG.warning('connect failed (%s); next reconnect in %.0fs',
                     reason, delay)

    def _schedule_reconnect(self, reason, force=False):
        """Start one reconnect attempt unless one is in flight or the
        backoff window has not elapsed. Returns True when scheduled."""
        global _client, _reconnect_attempts, _connect_generation
        global _connect_in_flight, _collector_started
        global _memory_collector_started, _memory_collector_generation
        global _memory_collector_heartbeat
        with _reconnect_lock:
            with _lock:
                if _connect_in_flight:
                    return False
                if not force and time.time() < _next_reconnect_at:
                    return False
                _reconnect_attempts += 1
                _connect_generation += 1
                generation = _connect_generation
                _connect_in_flight = True
                self.connected = False
                self.api = None
                _client = None
                # The old collector holds the closed SDK object. Allow a new
                # collector to be started after the reconnect completes, and
                # retire any previous collector thread so a reconnect never
                # leaves two collectors racing the same SDK session.
                _collector_started = False
                _memory_collector_started = False
                _memory_collector_generation += 1
                _memory_collector_heartbeat = None
                _state.update(status='reconnecting', reason=reason)
            threading.Thread(target=self._connect_worker, args=(generation,),
                             daemon=True, name='iqoption-reconnect').start()
            return True

    @staticmethod
    def _norm_symbol(symbol):
        return str(symbol).upper().replace('/', '').replace('_OTC', '-OTC')

    def _start_otc_collector(self):
        # The legacy SDK websocket is not thread-safe. Keep the optional
        # background OTC fan-out disabled by default so it cannot race the
        # authenticated session or the authoritative candle endpoint.
        enabled = os.getenv('ENABLE_OTC_COLLECTOR', 'false').lower() in ('1', 'true', 'yes')
        if not enabled:
            return
        global _collector_started
        with _lock:
            if _collector_started:
                return
            _collector_started = True
        threading.Thread(target=self._otc_collector, daemon=True, name='otc-candle-collector').start()

    def _start_memory_collector(self):
        """Continuous background collector: keep M1/M5 for the 10 real +
        10 OTC symbols in memory so the candles endpoint answers instantly
        instead of fetching from the provider on every request.
        Disable with GATEWAY_MEMORY_COLLECTOR=off."""
        if os.getenv('GATEWAY_MEMORY_COLLECTOR', 'on').lower() in ('0', 'off', 'false', 'no'):
            return
        global _memory_collector_started, _memory_collector_generation
        with _lock:
            if _memory_collector_started:
                return
            _memory_collector_started = True
            _memory_collector_generation += 1
            generation = _memory_collector_generation
        threading.Thread(target=self._memory_collector, args=(generation,),
                         daemon=True, name='gateway-memory-collector').start()

    def _memory_collector(self, generation):
        # One provider fetch per pass, paced, current-market universe first
        # (Aline's rule: OTC from 16:00 America/Sao_Paulo weekdays, all
        # weekend). The SDK session stays serialized via _provider_lock
        # inside candles(); HTTP fresh requests may wait behind one
        # in-flight collector fetch, never behind a queue of them.
        from datetime import datetime as _dt
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo('America/Sao_Paulo')
        except Exception:
            tz = timezone.utc
        global _memory_collector_heartbeat
        while True:
            try:
                with _lock:
                    if generation != _memory_collector_generation:
                        return
                    _memory_collector_heartbeat = time.time()
                if not self.connected or not self.api:
                    time.sleep(5)
                    continue
                local = _dt.now(tz)
                otc_hours = local.weekday() >= 5 or local.hour >= 16
                # Only the current market universe: refreshing real+OTC
                # (40 entries) overloads the single provider session and
                # it starts answering EMPTY_RESPONSE (2026-12-23).
                symbols = [s for s in _MEMORY_SYMBOLS
                           if s.endswith('-OTC') == otc_hours]
                fetched = False
                for symbol in symbols:
                    for interval in (60, 300):
                        required = MINIMUMS.get(interval, 0)
                        with _lock:
                            due = _memory.due(symbol, interval, required)
                        if not due:
                            continue
                        market = 'OTC' if symbol.endswith('-OTC') else 'REAL'
                        try:
                            result = self.candles(
                                symbol, interval, SEED_COUNTS[interval],
                                market, allow_cache=False)
                        except Exception as exc:  # one entry never kills the collector
                            result = {'status': 'ERROR',
                                      'provider_status': type(exc).__name__}
                        if result.get('status') != 'OK':
                            # Back this entry off so other symbols keep
                            # refreshing instead of ageing out behind it.
                            with _lock:
                                _memory.record_failure(
                                    symbol, interval,
                                    result.get('provider_status')
                                    or result.get('status') or 'EMPTY_RESPONSE')
                        fetched = True
                        break
                    if fetched:
                        break
                time.sleep(4 if fetched else 10)
            except Exception as exc:
                _LOG.warning('memory collector error: %s', type(exc).__name__)
                time.sleep(10)

    def candle_health(self):
        """Honest candle freshness + collector liveness for /health."""
        now = time.time()
        with _lock:
            health = _memory.health(now=now)
            heartbeat = _memory_collector_heartbeat
            health['collector_alive'] = bool(
                _memory_collector_started and heartbeat is not None
                and now - heartbeat <= 60)
            health['collector_heartbeat_ago_seconds'] = (
                None if heartbeat is None else round(now - heartbeat, 1))
            health['empty_response_streak'] = _empty_response_streak
            return health

    def _note_provider_outcome(self, got_candles):
        """Track empty provider responses; reconnect a silently dead session."""
        global _empty_response_streak, _last_empty_reconnect_at
        with _lock:
            if got_candles:
                _empty_response_streak = 0
                return
            _empty_response_streak += 1
            streak = _empty_response_streak
            now = time.time()
            due = (streak >= EMPTY_RESPONSE_RECONNECT_THRESHOLD
                   and now - _last_empty_reconnect_at
                   >= EMPTY_RESPONSE_RECONNECT_COOLDOWN
                   and _state.get('status') == 'connected')
            if due:
                _last_empty_reconnect_at = now
                _empty_response_streak = 0
        if due:
            _LOG.warning('empty provider responses x%s; reconnecting session',
                         streak)
            self._schedule_reconnect('IQ_OPTION_EMPTY_RESPONSES', force=True)

    def collector_status(self):
        now = time.time()
        with _lock:
            out = dict(_stream_diag)
            out['subscribed'] = dict(_stream_diag.get('subscribed', {}))
            out['updated'] = dict(_stream_diag.get('updated', {}))
            out['errors'] = dict(_stream_diag.get('errors', {}))
            out['cache_keys'] = [f'{s}:{i}' for (s, i) in _candle_cache.keys()]
            out['fresh_60s'] = sum(1 for (s, i), rows in _candle_cache.items() if i == 60 and rows and now - float(rows[-1].get('timestamp', 0)) <= 900)
            out['fresh_300s'] = sum(1 for (s, i), rows in _candle_cache.items() if i == 300 and rows and now - float(rows[-1].get('timestamp', 0)) <= 900)
            out['warm_cache'] = dict(_warm_state)
            out['memory'] = _memory.status(now=now)
            return out

    def _normalize_warm_symbols(self, symbols=None):
        raw = symbols or _REAL_FX_SYMBOLS
        if isinstance(raw, str):
            raw = raw.replace(',', ' ').split()
        normalized = list(dict.fromkeys(self._norm_symbol(x) for x in raw if str(x).strip()))
        if not normalized or len(normalized) > 10:
            return [], 'WARM_SYMBOL_COUNT_OUT_OF_RANGE'
        is_otc = {symbol.endswith('-OTC') for symbol in normalized}
        if len(is_otc) != 1:
            return [], 'WARM_MIXED_MARKETS_NOT_SUPPORTED'
        for symbol in normalized:
            base = symbol[:-4] if symbol.endswith('-OTC') else symbol
            if base not in _REAL_FX_SYMBOLS:
                return [], f'UNAUTHORIZED_WARM_SYMBOL:{symbol}'
        return normalized, None

    def start_warm_collector(self, symbols=None):
        global _warm_thread, _warm_state
        normalized, error = self._normalize_warm_symbols(symbols)
        if error:
            return {'ok': False, 'ready': False, 'status': 'blocked', 'reason': error,
                    'read_only': True, 'execution_allowed': False}
        if not self.connected or not self.api:
            return {'ok': False, 'ready': False, 'status': 'connecting',
                    'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING',
                    'read_only': True, 'execution_allowed': False}
        if _collector_started:
            return {'ok': False, 'ready': False, 'status': 'busy',
                    'reason': 'LEGACY_OTC_COLLECTOR_ACTIVE',
                    'read_only': True, 'execution_allowed': False}
        market_type = 'OTC' if normalized[0].endswith('-OTC') else 'REAL'
        with _lock:
            if _warm_thread is not None and _warm_thread.is_alive():
                serving = set(_warm_state.get('symbols') or [])
                if set(normalized).issubset(serving):
                    ready = set(normalized).issubset(set(_warm_state.get('ready_symbols') or []))
                    return {**dict(_warm_state), 'symbols': normalized, 'ok': ready,
                            'ready': ready}
                return {'ok': False, 'ready': False, 'status': 'busy',
                        'reason': 'WARM_COLLECTOR_ALREADY_SERVING_ANOTHER_UNIVERSE',
                        'warm_cache': dict(_warm_state), 'read_only': True,
                        'execution_allowed': False}
            _warm_state = {'status': 'seeding', 'symbols': normalized,
                           'market_type': market_type, 'started_at': time.time(),
                           'seeded_symbols': [], 'ready_symbols': [], 'errors': {},
                           'updated': {}, 'subscriptions': {}, 'subscription_pending': {}, 'read_only': True,
                           'execution_allowed': False}
            _warm_thread = threading.Thread(target=self._warm_collector,
                                            args=(normalized, market_type),
                                            daemon=True, name='iq-live-warm-cache')
            _warm_thread.start()
            return {**dict(_warm_state), 'ok': False, 'ready': False}

    def _warm_collector(self, symbols, market_type):
        global _warm_assets, _warm_payouts, _warm_state
        # Request extra rows because the provider includes the current open bar;
        # readiness still requires 1000/30 CLOSED candles in live_stream_cache.
        intervals = ((60, 1002), (300, 32))
        try:
            for symbol in symbols:
                if not self.connected or not self.api:
                    raise RuntimeError('IQ_OPTION_DISCONNECTED_DURING_WARMUP')
                for interval, count in intervals:
                    payload = self.candles(symbol, interval, count, market_type,
                                           allow_cache=False)
                    rows = payload.get('candles') or []
                    required = count
                    if payload.get('status') != 'OK' or len(rows) < required:
                        with _lock:
                            _warm_state['errors'][f'{symbol}:{interval}'] = (
                                payload.get('error_type') or payload.get('error_message')
                                or f'INSUFFICIENT_HISTORY:{len(rows)}<{required}')
                        continue
                    with _lock:
                        _candle_cache[(symbol, interval)] = merge_rows(
                            _candle_cache.get((symbol, interval), []), rows,
                            1001 if interval == 60 else 120)
                # Subscribe only after the official symbol mapping and historical
                # seed have succeeded for this pair. The SDK worker remains single-flight.
                for interval, _ in intervals:
                    with _lock:
                        api = self.api if self.connected else None
                    if api is None:
                        raise RuntimeError('IQ_OPTION_DISCONNECTED_DURING_SUBSCRIBE')
                    def subscribe(api=api, symbol=symbol, interval=interval):
                        return _queue_candle_stream_subscription(api, symbol, interval, 120)
                    with _provider_lock:
                        queued = _bounded_call(subscribe, timeout=8)
                    key = f'{symbol}:{interval}'
                    with _lock:
                        _warm_state.setdefault('subscriptions', {})[key] = False
                        _warm_state.setdefault('subscription_pending', {})[key] = bool(queued)
                    if not queued:
                        with _lock:
                            _warm_state['errors'][f'{key}:subscribe'] = 'STREAM_SUBSCRIBE_QUEUE_FAILED'
                with _lock:
                    if symbol not in _warm_state['seeded_symbols']:
                        _warm_state['seeded_symbols'].append(symbol)
            catalog = self.assets('all')
            assets = catalog.get('assets', []) if catalog.get('ok') else []
            payouts = {}
            for item in assets:
                raw_name = self._norm_symbol(item.get('symbol', ''))
                name = raw_name.removesuffix('-OP').removesuffix('_OP')
                instrument = str(item.get('instrument') or '').lower()
                if name and item.get('payout') is not None and instrument in ('binary', 'turbo'):
                    payouts.setdefault(name, {})[instrument] = item.get('payout')
            with _lock:
                _warm_assets = assets
                _warm_payouts = payouts
                _warm_state['status'] = 'warming'

            # One warm-up window, followed by a single serialized poll loop.
            # HTTP scans read only this buffer and therefore never race the SDK.
            time.sleep(5)
            while True:
                if not self.connected or not self.api:
                    with _lock:
                        _warm_state['status'] = 'disconnected'
                        _warm_state['reason'] = 'IQ_OPTION_DISCONNECTED'
                    break
                for symbol in symbols:
                    for interval, _ in intervals:
                        key = f'{symbol}:{interval}'
                        with _lock:
                            api = self.api if self.connected else None
                            subscribed = _warm_state.get('subscriptions', {}).get(key) is True
                            pending = _warm_state.get('subscription_pending', {}).get(key) is True
                        if api is None:
                            continue
                        if not subscribed and not pending:
                            def retry_subscribe(api=api, symbol=symbol, interval=interval):
                                return _queue_candle_stream_subscription(api, symbol, interval, 120)
                            with _provider_lock:
                                queued = bool(_bounded_call(retry_subscribe, timeout=8))
                            with _lock:
                                _warm_state.setdefault('subscription_pending', {})[key] = queued
                                if not queued:
                                    _warm_state['errors'][f'{key}:subscribe'] = 'STREAM_SUBSCRIBE_QUEUE_FAILED'
                            pending = queued
                        if not subscribed and not pending:
                            continue
                        with _provider_lock:
                            raw = _bounded_call(api.get_realtime_candles, symbol,
                                                interval, timeout=8)
                        ack = _candle_stream_ack(api, symbol, interval)
                        if not isinstance(raw, dict) or not raw:
                            with _lock:
                                if ack:
                                    _warm_state['errors'][f'{symbol}:{interval}:stream'] = 'REALTIME_STREAM_EMPTY'
                            continue
                        if not ack:
                            # Do not treat history preloaded by the SDK as proof
                            # that the live subscription is active.
                            continue
                        with _lock:
                            _warm_state.setdefault('subscriptions', {})[key] = True
                            _warm_state.setdefault('subscription_pending', {})[key] = False
                            _warm_state['errors'].pop(f'{key}:subscribe', None)
                        rows = [{'timestamp': ts, 'open': candle.get('open'),
                                 'high': candle.get('max', candle.get('high')),
                                 'low': candle.get('min', candle.get('low')),
                                 'close': candle.get('close'),
                                 'volume': candle.get('volume', 0)}
                                for ts, candle in raw.items() if isinstance(candle, dict)]
                        if not rows:
                            continue
                        updated_at = time.time()
                        with _lock:
                            _candle_cache[(symbol, interval)] = merge_rows(
                                _candle_cache.get((symbol, interval), []), rows,
                                1001 if interval == 60 else 120)
                            _warm_updates[(symbol, interval)] = updated_at
                            key = f'{symbol}:{interval}'
                            _warm_state['updated'][key] = updated_at
                            _warm_state['errors'].pop(f'{key}:stream', None)
                    with _lock:
                        _stream_diag['polls'] += 1
                now = time.time()
                ready_symbols = []
                pair_status = {}
                with _lock:
                    cache_copy = {symbol: (_candle_cache.get((symbol, 60), []),
                                           _candle_cache.get((symbol, 300), []),
                                           _warm_updates.get((symbol, 60)),
                                           _warm_updates.get((symbol, 300)))
                                  for symbol in symbols}
                    subscriptions = dict(_warm_state.get('subscriptions', {}))
                for symbol, (m1_rows, m5_rows, m1_update, m5_update) in cache_copy.items():
                    assessment = assess_pair(m1_rows, m5_rows, m1_update, m5_update,
                                             now=now)
                    assessment = require_active_subscriptions(assessment, symbol, subscriptions)
                    pair_status[symbol] = assessment['errors']
                    if assessment['ready']:
                        ready_symbols.append(symbol)
                with _lock:
                    _warm_state['ready_symbols'] = ready_symbols
                    _warm_state['pair_status'] = pair_status
                    _warm_state['status'] = 'ready' if len(ready_symbols) == len(symbols) else 'warming'
                    _warm_state['updated_at'] = now
                time.sleep(2)
        except Exception as exc:
            with _lock:
                _warm_state['status'] = 'failed'
                _warm_state['reason'] = f'{type(exc).__name__}:{str(exc)[:160]}'

    def warm_snapshot_batch(self, symbols=None):
        global _warm_assets, _warm_payouts
        status = self.start_warm_collector(symbols)
        if status.get('status') in ('blocked', 'connecting', 'busy'):
            return {**status, 'source': LIVE_STREAM_SOURCE}
        normalized = status.get('symbols') or []
        if not normalized:
            return {'ok': False, 'ready': False, 'status': 'warming',
                    'reason': 'WARM_SYMBOLS_NOT_SET', 'read_only': True,
                    'execution_allowed': False}
        now = time.time()
        with _lock:
            cache_copy = {symbol: (_candle_cache.get((symbol, 60), []),
                                   _candle_cache.get((symbol, 300), []),
                                   _warm_updates.get((symbol, 60)),
                                   _warm_updates.get((symbol, 300)))
                          for symbol in normalized}
            subscriptions = dict(_warm_state.get('subscriptions', {}))
            assets = list(_warm_assets)
            payouts = {key: dict(value) for key, value in _warm_payouts.items()}
            state_copy = dict(_warm_state)
        pair_status = {}
        ready_symbols = []
        assessments = {}
        for symbol, values in cache_copy.items():
            assessment = assess_pair(*values, now=now)
            assessment = require_active_subscriptions(assessment, symbol, subscriptions)
            assessments[symbol] = assessment
            pair_status[symbol] = assessment['errors']
            if assessment['ready']:
                ready_symbols.append(symbol)
        all_ready = len(ready_symbols) == len(normalized)
        if not all_ready:
            # Partial readiness still carries the ready pairs' payloads: one
            # stuck pair must not discard fresh data for the rest. Consumers
            # re-validate each pair and block the missing ones explicitly;
            # not-ready pairs are never included with invented candles.
            partial_data = {symbol: pair_payload(symbol, assessments[symbol])
                            for symbol in ready_symbols}
            return {'ok': False, 'ready': False, 'partial': bool(ready_symbols),
                    'status': state_copy.get('status', 'warming'),
                    'requested_symbols': normalized, 'ready_symbols': ready_symbols,
                    'collected_symbols': list(ready_symbols),
                    'symbols': partial_data, 'assets': assets, 'payouts': payouts,
                    'pair_status': pair_status, 'reason': state_copy.get('reason'),
                    'source': LIVE_STREAM_SOURCE, 'cache_policy': 'direct_live_stream_buffer',
                    'observed_timestamp': now, 'read_only': True,
                    'execution_allowed': False, 'executor_enabled': False}
        data = {symbol: pair_payload(symbol, assessments[symbol]) for symbol in normalized}
        return {'ok': True, 'ready': True, 'status': 'ready',
                'requested_symbols': normalized, 'collected_symbols': normalized,
                'ready_symbols': ready_symbols, 'pair_status': pair_status,
                'symbols': data, 'assets': assets, 'payouts': payouts,
                'source': LIVE_STREAM_SOURCE, 'cache_policy': 'direct_live_stream_buffer',
                'observed_timestamp': now, 'read_only': True,
                'execution_allowed': False, 'executor_enabled': False}

    def _otc_collector(self):
        # IQ websocket is not safe to flood with dozens of subscriptions.
        # Rotate a small group and retain each completed group in cache.
        configured = os.getenv('OTC_SYMBOLS', 'EURUSD-OTC GBPUSD-OTC USDJPY-OTC AUDUSD-OTC USDCAD-OTC USDCHF-OTC NZDUSD-OTC EURGBP-OTC EURJPY-OTC GBPJPY-OTC').replace(',', ' ').split()
        symbols = [self._norm_symbol(x) for x in configured]
        # Empty OTC_SYMBOLS means discover all valid FX OTC pairs; do not
        # silently fall back to four majors in the production collector.
        discovered = bool(symbols)
        index = 0
        while True:
            try:
                with _lock:
                    api = self.api if self.connected else None
                if api is None:
                    time.sleep(5); continue
                if not discovered:
                    try:
                        catalog = self.assets('binary')
                        with _lock:
                            _stream_diag['discovery'] = {'ok': bool(catalog.get('ok')), 'count': len(catalog.get('assets') or []), 'reason': catalog.get('reason')}
                        # Use the same strict FX shape as the scan, but do not
                        # depend on broker naming quirks in the helper predicate.
                        raw_assets = catalog.get('assets') or []
                        found = []
                        for item in raw_assets:
                            name = self._norm_symbol(item.get('symbol',''))
                            base = name[:-4] if name.upper().endswith('-OTC') else ''
                            if (item.get('open', True) and len(base) == 6 and
                                base[:3] in _FX_CODES and base[3:] in _FX_CODES):
                                found.append(name)
                        with _lock:
                            _stream_diag['discovery']['fx_open_count'] = len(found)
                        if found:
                            symbols = list(dict.fromkeys(found)); discovered = True
                    except Exception as exc:
                        with _lock:
                            _stream_diag['discovery'] = {'ok': False, 'error': f'{type(exc).__name__}:{str(exc)[:160]}'}

                with _lock:
                    _stream_diag['started_at'] = _stream_diag.get('started_at') or time.time()
                # Controlled rotation: keep the SDK websocket stable instead
                # of opening dozens of OTC subscriptions at once.
                if not symbols:
                    time.sleep(5); continue
                batch = symbols[index:index + 6]
                if not batch:
                    index = 0; continue
                for symbol in batch:
                    for interval in (60, 300):
                        try:
                            def start_stream(api=api, symbol=symbol, interval=interval):
                                api.start_candles_stream(symbol, interval, 120)
                                return True
                            if not _bounded_call(start_stream, timeout=8):
                                raise TimeoutError('IQ_OPTION_SDK_BUSY_OR_TIMEOUT')
                            with _lock:
                                _stream_diag['subscribed'][f'{symbol}:{interval}'] = time.time()
                        except Exception as exc:
                            with _lock:
                                _stream_diag['errors'][f'{symbol}:{interval}'] = f'{type(exc).__name__}:{str(exc)[:120]}'
                            if 'websocket' in str(exc).lower() or 'closed' in str(exc).lower():
                                raise
                # One warm-up window per small batch, then read repeatedly.
                time.sleep(5)
                for _ in range(3):
                    for symbol in batch:
                        for interval in (60, 300):
                            raw = _bounded_call(api.get_realtime_candles, symbol, interval, timeout=8) or {}
                            rows = [{'timestamp': ts, 'open': c.get('open'), 'high': c.get('max'), 'low': c.get('min'), 'close': c.get('close'), 'volume': c.get('volume', 0)} for ts, c in raw.items()]
                            # Some OTC symbols accept subscription but emit no
                            # realtime map. Fall back to bounded REST candles.
                            if not rows:
                                fallback = _bounded_call(api.get_candles, symbol, interval, 120, time.time(), timeout=15)
                                rows = [{'timestamp': c.get('from'), 'open': c.get('open'), 'high': c.get('max'), 'low': c.get('min'), 'close': c.get('close'), 'volume': c.get('volume', 0)} for c in (fallback or [])]
                            if rows:
                                with _lock:
                                    _stream_diag['updated'][f'{symbol}:{interval}'] = float(max(rows, key=lambda x: x['timestamp']).get('timestamp', 0))
                                    _stream_diag['polls'] += 1
                                    _candle_cache[(symbol, interval)] = sorted(rows, key=lambda x: x['timestamp'])[-120:]
                    time.sleep(2)
                index += 6
                if index >= len(symbols):
                    index = 0
            except Exception as exc:
                reason = str(exc)[:160]
                with _lock:
                    _stream_diag['collector_error'] = f'{type(exc).__name__}:{reason}'
                if 'websocket' in reason.lower() or 'closed' in reason.lower():
                    self._schedule_reconnect('IQ_OPTION_OTC_STREAM_DROPPED', force=True)
                time.sleep(10)

    def _wait_for_connection(self, timeout=35):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with _lock:
                if self.connected and self.api and _state.get('status') == 'connected':
                    return True
                state = _state.get('status')
            if state not in ('connecting', 'reconnecting'):
                # Backoff-paced: candle requests must not hammer the login.
                self._schedule_reconnect('IQ_OPTION_PROVIDER_SESSION_LOST')
            time.sleep(1)
        return False

    def connect(self):
        if self.connected and self.api: return True, 'CONNECTED_READ_ONLY'
        self._schedule_reconnect(_state.get('reason') or 'IQ_OPTION_RECONNECT_REQUIRED')
        return False, _state.get('reason') or 'IQ_OPTION_RECONNECTING'

    def candles(self, symbol, interval=60, count=1000, market_type=None, allow_cache=True):
        """Return only a validated, fresh, sufficiently deep historical dataset."""
        requested_at = time.time()
        requested_symbol = str(symbol).upper()
        interval = int(interval)
        timeframe = TIMEFRAME_NAMES.get(interval, "UNKNOWN")
        required = MINIMUMS.get(interval)
        market_type = str(market_type or "UNKNOWN").upper()
        normalized = self._norm_symbol(requested_symbol)
        provider_symbol = normalized
        request_id = uuid.uuid4().hex
        base = {
            "request_id": request_id, "market_type": market_type, "symbol_requested": requested_symbol,
            "symbol_normalized": normalized, "symbol_sent_to_provider": provider_symbol,
            "timeframe": timeframe, "interval": interval,
            "provider": "IQ_OPTION_DIRECT", "provider_method": "IQ_Option.get_candles",
            "endpoint_or_provider_method": "IQ_Option.get_candles",
            "request_timestamp": datetime.fromtimestamp(requested_at, timezone.utc).isoformat(),
            "candles_requested": int(count), "cache_hit": False, "cache_size": 0,
            "historical_requested": True, "historical_received": 0, "backfill_attempt": 0,
            "attempts": [], "read_only": True,
            "session_id": _session_id, "connection_state": _state.get('status'),
            "connection_reconnect_attempt": _reconnect_attempts
        }
        expected_otc = requested_symbol.endswith("-OTC")
        # These fields are populated for every market type so the trace is
        # comparable between REAL and OTC requests.
        base.update({
            "active_id_before": None,
            "active_id_after": None,
            "mapping_source": "NOT_ATTEMPTED",
            "mapping_updated": False,
            "active_id_resolution_status": "NOT_ATTEMPTED",
        })
        if market_type not in ("REAL", "OTC") or expected_otc != (market_type == "OTC"):
            base.update(status="ERROR", provider_status="SYMBOL_MARKET_TYPE_MISMATCH", validation_status="ERROR", freshness_status="ERROR",
                        error_type="SYMBOL_MARKET_TYPE_MISMATCH", error_message=f"{requested_symbol}:{market_type}", candles_received=0,
                        response_timestamp=datetime.now(timezone.utc).isoformat())
            _trace(base.copy()); return base
        if not self.connected or not self.api:
            base.update(status="ERROR", provider_status="NOT_CONNECTED", validation_status="ERROR", freshness_status="ERROR",
                        error_type="NOT_CONNECTED", error_message=_state.get('reason') or 'IQ_OPTION_NOT_CONNECTED', candles_received=0)
            base["response_timestamp"] = datetime.now(timezone.utc).isoformat(); _trace(base.copy()); return base
        if required is None:
            base.update(status="ERROR", provider_status="INVALID_TIMEFRAME", validation_status="ERROR", freshness_status="ERROR",
                        error_type="INVALID_TIMEFRAME", error_message=f"unsupported_interval={interval}", candles_received=0)
            base["response_timestamp"] = datetime.now(timezone.utc).isoformat(); _trace(base.copy()); return base
        target_count = max(required, min(int(count), 3000))
        if allow_cache and required is not None:
            with _lock:
                mem_rows, mem_age = _memory.servable(normalized, interval, required)
                mem_updated = _memory.updated.get((normalized, interval))
            if mem_rows:
                validation = validate_candles(mem_rows, interval, required,
                                              symbol=requested_symbol,
                                              market_type=market_type)
                if validation.status == "PASS":
                    base.update(status="OK", source="IQ_OPTION_MEMORY_CACHE",
                                cache_hit=True, cache_size=len(mem_rows),
                                cache_fresh=True,
                                memory_last_closed_age_seconds=(
                                    None if mem_age is None else round(mem_age, 1)),
                                memory_updated_ago_seconds=(
                                    None if mem_updated is None else
                                    round(time.time() - mem_updated, 1)),
                                candles_received=validation.valid,
                                validation=validation.to_dict(),
                                validation_status=validation.status,
                                freshness_status=validation.freshness_status,
                                provider_status="MEMORY_CACHE",
                                historical_received=0,
                                response_timestamp=datetime.now(timezone.utc).isoformat(),
                                candles=sorted(mem_rows, key=lambda x: x["timestamp"])[-target_count:])
                    _trace(base.copy()); return base
        try:
            target = target_count; best = []
            cursor = time.time()
            for attempt in range(1, 4):
                with _provider_lock:
                    if not self._wait_for_connection(timeout=35):
                        raw = None; provider_state = _state.get('status')
                    else:
                        with _lock:
                            api = self.api if self.connected else None
                            base["connection_state"] = _state.get('status')
                            base["session_id"] = _session_id

                        # Symbols are resolved only through the SDK's official
                        # binary/turbo initializer. This method mutates
                        # OP_code.ACTIVES from the provider init payload; no
                        # local alias or guessed active ID is introduced.
                        if api:
                            before = OP_code.ACTIVES.get(provider_symbol)
                            base["active_id_before"] = before
                            base["mapping_source"] = "IQ_Option.get_ALL_Binary_ACTIVES_OPCODE"
                            # Refreshing the active-id registry on every
                            # request was a major latency source; only
                            # refresh when this symbol is not resolved yet.
                            refresh_result = (None if before is not None else
                                              _bounded_call(api.get_ALL_Binary_ACTIVES_OPCODE, timeout=35))
                            after = OP_code.ACTIVES.get(provider_symbol)
                            base["active_id_after"] = after
                            base["mapping_updated"] = before != after and after is not None
                            base["active_id_resolution_status"] = "RESOLVED" if after is not None else "ACTIVE_ID_UNAVAILABLE"
                            if after is None:
                                # Do not invoke get_candles with an unresolved
                                # provider symbol.  The official refresh result
                                # itself is not treated as an active ID.
                                base["provider_status"] = "ACTIVE_ID_UNAVAILABLE"
                                base["status"] = "ERROR"
                                base["validation_status"] = "ERROR"
                                base["freshness_status"] = "ERROR"
                                base["error_type"] = "ACTIVE_ID_UNAVAILABLE"
                                base["error_message"] = "get_ALL_Binary_ACTIVES_OPCODE did not populate OP_code.ACTIVES"
                                base["mapping_refresh_return_type"] = type(refresh_result).__name__
                                base["candles_received"] = 0
                                base["response_timestamp"] = datetime.now(timezone.utc).isoformat()
                                _trace(base.copy())
                                return base
                        raw = _bounded_call(api.get_candles, provider_symbol, interval, target, cursor, timeout=25) if api else None
                        provider_state = _state.get('status')
                        if raw is None and provider_state != 'connected':
                            self._schedule_reconnect('IQ_OPTION_PROVIDER_CALL_FAILED', force=True)
                rows = [{"timestamp": c.get("from"), "open": c.get("open"), "high": c.get("max"), "low": c.get("min"), "close": c.get("close"), "volume": c.get("volume", 0)} for c in (raw or [])]
                response_type = type(raw).__name__ if raw is not None else "NoneType"
                response_length = len(raw) if hasattr(raw, '__len__') else None
                sdk_response = "NONE" if raw is None else "EMPTY_LIST" if isinstance(raw, list) and not raw else "OBJECT_WITH_DATA" if response_length else "OBJECT_EMPTY"
                base["response_type"] = response_type
                base["response_length"] = response_length
                base["sdk_response"] = sdk_response
                base["attempts"].append({"attempt": attempt, "kind": "historical", "requested": target, "received": len(rows), "cursor": cursor, "provider_status": "OK" if rows else "EMPTY_RESPONSE", "connection_state": provider_state, "request_attempt": attempt, "connection_reconnect_attempt": _reconnect_attempts, "provider": "IQ_OPTION_DIRECT", "sdk_method": "IQ_Option.get_candles", "symbol_sent_to_provider": provider_symbol, "interval": interval, "count": target, "start": cursor, "response_type": response_type, "response_length": response_length, "sdk_response": sdk_response})
                base["historical_received"] = max(base["historical_received"], len(rows))
                if attempt > 1:
                    base["backfill_attempt"] = attempt
                best = sorted({float(x["timestamp"]): x for x in best + rows if x.get("timestamp") is not None}.values(), key=lambda x: x["timestamp"])
                # Continue paging to the requested depth, not merely the
                # minimum valid depth; warmup may need an extra row because
                # the provider includes the currently open candle.
                if len(best) >= target: break
                if not rows:
                    # Empty provider answer: retrying immediately 3x
                    # only adds load and returns empty again.
                    break
                if best: cursor = min(float(x["timestamp"]) for x in best) - interval
                time.sleep(0.4 * attempt)
            # Historical batch scans can opt out of the stream cache.  This is
            # important for a same-snapshot committee: every pair must be
            # refreshed by the provider, never silently completed by an older
            # stream sample.
            cached = []
            if allow_cache:
                with _lock:
                    cached = list(_candle_cache.get((normalized, interval), [])); base["cache_size"] = len(cached)
                cache_now = time.time()
                cached = [x for x in cached if x.get("timestamp") is not None and cache_now - float(x["timestamp"]) <= 900]
            base["cache_fresh"] = bool(cached)
            if allow_cache and len(cached) >= required:
                merged = sorted({float(x["timestamp"]): x for x in cached + best if x.get("timestamp") is not None}.values(), key=lambda x: x["timestamp"])
                if len(merged) > len(best): base["cache_hit"] = True
                best = merged
            if best:
                with _lock:
                    _memory.put(normalized, interval, best)
            self._note_provider_outcome(bool(best))
            validation = validate_candles(best, interval, required, symbol=requested_symbol, market_type=market_type)
            base.update({"candles_received": validation.valid, "validation": validation.to_dict(), "validation_status": validation.status,
                         "freshness_status": validation.freshness_status, "provider_status": "OK" if best else "EMPTY_RESPONSE",
                         "response_timestamp": datetime.now(timezone.utc).isoformat()})
            if validation.status == "PASS":
                base.update(status="OK", source="IQ_OPTION_HISTORICAL" if not base["cache_hit"] else "IQ_OPTION_HISTORICAL_PLUS_CACHE", candles=sorted(best, key=lambda x: x["timestamp"])[-target:])
            else:
                base.update(status="DATA_INSUFFICIENT" if validation.status == "INSUFFICIENT_DATA" else "ERROR",
                            error_type="INSUFFICIENT_DATA" if validation.status == "INSUFFICIENT_DATA" else validation.status,
                            error_message=validation.reason, candles=sorted(best, key=lambda x: x.get("timestamp", 0)))
            _trace(base.copy()); return base
        except Exception as exc:
            base.update(status="ERROR", provider_status="PROVIDER_ERROR", validation_status="ERROR", freshness_status="ERROR",
                        error_type=type(exc).__name__, error_message=str(exc)[:240], candles_received=0,
                        response_timestamp=datetime.now(timezone.utc).isoformat())
            _trace(base.copy()); return base

    def request_trace(self):
        with _lock: return list(_request_trace)

    def _init_snapshot(self):
        with _provider_lock:
            data = _bounded_call(self.api.get_all_init_v2, timeout=35)
            if isinstance(data, dict): return data.get('result', data)
            data = _bounded_call(self.api.get_all_init, timeout=35)
            if isinstance(data, dict): return data.get('result', data)
            return None

    def payout(self, symbol, instrument='binary'):
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        try:
            symbol = str(symbol).upper().replace('/', '')
            # This SDK exposes binary/turbo payout through the init snapshot.
            snap = self._init_snapshot()
            if not isinstance(snap, dict):
                return {'ok': False, 'symbol': symbol, 'reason': 'PAYOUT_SNAPSHOT_TIMEOUT', 'read_only': True}
            row = {}
            for kind in ('binary', 'turbo'):
                for _, active in (snap.get(kind, {}).get('actives', {}) or {}).items():
                    name = str(active.get('name','')).split('.')[-1].upper()
                    aliases = {symbol, symbol.replace('-OTC', '_OTC'), symbol.replace('-OTC', '_OTC').replace('-', '_')}
                    # IQ Option labels real binary/turbo instruments with -op
                    # in the asset catalog (e.g. AUDUSD-op), while candles use
                    # the canonical AUDUSD symbol.
                    canonical_name = name.removesuffix('-OP').removesuffix('_OP')
                    if name in aliases or canonical_name in aliases:
                        option = active.get('option', {}).get('profit', {})
                        if 'commission' in option: row[kind] = (100.0 - float(option['commission'])) / 100.0
            if not row:
                # Some IQ sessions expose real binary/turbo profit through
                # get_all_profit instead of the init snapshot.
                try:
                    if callable(getattr(self.api, 'get_all_profit', None)):
                        with _provider_lock:
                            profits = _bounded_call(self.api.get_all_profit, timeout=15)
                    else:
                        profits = {}
                    if isinstance(profits, dict):
                        # iqoptionapi normally returns {SYMBOL: {turbo: ..., binary: ...}},
                        # while some gateway builds return the inverse orientation.
                        orientations = [profits.get(symbol), profits.get(symbol + '-op'), profits.get(symbol.replace('-OTC', '_OTC')), profits.get(symbol.replace('-OTC', '_OTC') + '-op')]
                        for kind in ('binary', 'turbo'):
                            candidate = None
                            for container in orientations:
                                if isinstance(container, dict):
                                    candidate = container.get(kind)
                                    if candidate is not None: break
                            if candidate is None:
                                candidate = profits.get(kind, {}).get(symbol) if isinstance(profits.get(kind), dict) else None
                            if isinstance(candidate, dict):
                                candidate = candidate.get('profit') or candidate.get('value') or candidate.get('commission')
                            if candidate is not None:
                                value = float(candidate)
                                row[kind] = (100.0 - value) / 100.0 if value > 1 and value <= 100 else (value / 100.0 if value > 1 else value)
                except Exception:
                    pass
            if not row:
                return {'ok': False, 'symbol': symbol, 'reason': 'ASSET_NOT_IN_PROFIT_SNAPSHOT', 'read_only': True}
            key = 'turbo' if instrument in ('turbo', 'turbo-option') else 'binary'
            value = row.get(key)
            if value is None:
                return {'ok': False, 'symbol': symbol, 'instrument': key, 'reason': 'PAYOUT_NOT_AVAILABLE', 'read_only': True}
            return {'ok': True, 'symbol': symbol, 'instrument': key, 'payout': float(value), 'payout_percent': round(float(value) * 100, 2), 'source': 'IQ_OPTION_DIRECT', 'read_only': True}
        except Exception: return {'ok': False, 'reason': 'IQ_OPTION_PAYOUT_UNAVAILABLE', 'read_only': True}

    def realtime_candles(self, symbol, interval=60, maxdict=20):
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        symbol = str(symbol).upper().replace('/', '')
        interval = int(interval)
        api = self.api

        def read_stream():
            api.start_candles_stream(symbol, interval, int(maxdict))
            try:
                data = api.get_realtime_candles(symbol, interval) or {}
                candles = [{'timestamp': ts, 'open': c.get('open'), 'high': c.get('max'),
                            'low': c.get('min'), 'close': c.get('close'),
                            'volume': c.get('volume', 0)} for ts, c in data.items()]
                return {'ok': bool(candles), 'symbol': symbol, 'interval_seconds': interval,
                        'candles': sorted(candles, key=lambda x: x['timestamp'])[-2:],
                        'retrieved_at': time.time(), 'source': 'IQ_OPTION_DIRECT',
                        'read_only': True,
                        **({} if candles else {'reason': 'REALTIME_STREAM_EMPTY'})}
            finally:
                stop = getattr(api, 'stop_candles_stream', None)
                if callable(stop):
                    try: stop(symbol, interval)
                    except Exception: pass

        with _provider_lock:
            result = _bounded_call(read_stream, timeout=10)
        if result is None:
            return {'ok': False, 'symbol': symbol, 'interval_seconds': interval,
                    'reason': 'IQ_OPTION_SDK_BUSY_OR_TIMEOUT', 'read_only': True}
        return result

    def digital_strike(self, symbol, duration=60):
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        try:
            symbol = str(symbol).upper().replace('/', '')
            fn = getattr(self.api, 'get_realtime_strike_list', None)
            if not callable(fn): return {'ok': False, 'reason': 'DIGITAL_STRIKE_NOT_EXPOSED_BY_SDK', 'read_only': True}
            with _provider_lock:
                strike = _bounded_call(fn, symbol, int(duration), timeout=10)
            if strike is None: return {'ok': False, 'reason': 'IQ_OPTION_SDK_BUSY_OR_TIMEOUT', 'read_only': True}
            return {'ok': True, 'symbol': symbol, 'duration': int(duration), 'strike': strike, 'source': 'IQ_OPTION_DIRECT', 'read_only': True}
        except Exception: return {'ok': False, 'reason': 'DIGITAL_STRIKE_UNAVAILABLE', 'read_only': True}

    def commission(self, instrument='binary'):
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        try:
            sub = getattr(self.api, 'subscribe_commission_changed', None); get = getattr(self.api, 'get_commission_change', None)
            if not callable(get): return {'ok': False, 'reason': 'COMMISSION_METHOD_UNAVAILABLE', 'read_only': True}
            def read_commission():
                if callable(sub): sub(instrument)
                return get(instrument)
            with _provider_lock:
                value = _bounded_call(read_commission, timeout=10)
            return {'ok': value is not None, 'instrument': instrument, 'commission': value,
                    'reason': None if value is not None else 'IQ_OPTION_SDK_BUSY_OR_TIMEOUT',
                    'source': 'IQ_OPTION_DIRECT', 'read_only': True}
        except Exception: return {'ok': False, 'reason': 'COMMISSION_UNAVAILABLE', 'read_only': True}

    def snapshot_batch(self, symbols):
        """Collect a fresh, complete snapshot for every requested pair.

        Batch mode deliberately bypasses the stream cache.  The returned
        envelope is only OK when every requested pair has all required
        timeframes, so callers cannot mistake a partial scan for consensus.
        """
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        asset_response = self.assets('all')
        assets = asset_response.get('assets', []) if asset_response.get('ok') else []
        payouts = {}
        for item in assets:
            if item.get('payout') is not None:
                payouts.setdefault(item.get('symbol'), {})[item.get('instrument')] = item.get('payout')
        requested = list(dict.fromkeys(str(x).upper() for x in (symbols or []) if str(x).strip()))
        data, failures = {}, {}
        for symbol in requested:
            kind = 'OTC' if symbol.endswith('-OTC') else 'REAL'
            m1 = self.candles(symbol, 60, 1000, kind, allow_cache=False)
            m1_rows = m1.get('candles', []) if isinstance(m1, dict) else []
            m3_rows = aggregate_m1_to_m3(m1_rows, required=120)
            m3_ok = m1.get('status') == 'OK' and len(m3_rows) >= 120
            m3 = {
                'status': 'OK' if m3_ok else 'DATA_INSUFFICIENT',
                'provider_status': 'OK' if m3_ok else 'AGGREGATED_M3_INSUFFICIENT',
                'validation_status': 'PASS' if m3_ok else 'INSUFFICIENT_DATA',
                'freshness_status': m1.get('freshness_status', 'ERROR'),
                'candles_received': len(m3_rows), 'candles': m3_rows,
                'timeframe': 'M3', 'interval': 180,
                'source': 'IQ_OPTION_M1_AGGREGATED_3M', 'read_only': True,
            }
            rows = {
                'm1': m1,
                'm3': m3,
                # Request one extra M5 bar because the latest provider bar may
                # still be forming; downstream consumers must retain 30 closed bars.
                'm5': self.candles(symbol, 300, 31, kind, allow_cache=False),
                'cache_policy': 'bypass',
            }
            # Sample the realtime stream only after historical retrieval so its
            # retrieval metadata truthfully reflects a recent quote observation.
            realtime = self.realtime_candles(symbol, 60, 20)
            realtime_rows = realtime.get('candles', []) if isinstance(realtime, dict) else []
            live_quote = realtime_rows[-1].get('close') if realtime_rows else None
            rows.update({
                'realtime': realtime_rows, 'quote': live_quote,
                'quote_source': 'IQ_OPTION_REALTIME_CANDLE' if live_quote is not None else 'UNAVAILABLE',
                'realtime_retrieved_at': realtime.get('retrieved_at') if isinstance(realtime, dict) else None,
                'realtime_source': realtime.get('source') if isinstance(realtime, dict) else None,
                'realtime_read_only': bool(realtime.get('read_only')) if isinstance(realtime, dict) else True,
                'realtime_status': 'OK' if isinstance(realtime, dict) and realtime.get('ok') else 'UNAVAILABLE',
                # Candle timestamps are bucket timestamps, not exchange tick timestamps.
                'quote_candle_bucket_timestamp': realtime_rows[-1].get('timestamp') if realtime_rows else None,
            })
            data[symbol] = rows
            bad = [tf for tf in ('m1', 'm3', 'm5') if rows[tf].get('status') != 'OK']
            if bad:
                failures[symbol] = {'timeframes': bad, 'reason': 'FRESH_PROVIDER_DATA_UNAVAILABLE'}
        return {'ok': not failures and len(data) == len(requested), 'requested_symbols': requested,
                'collected_symbols': list(data), 'failed_symbols': failures,
                'assets': assets, 'payouts': payouts, 'symbols': data,
                'source': 'IQ_OPTION_DIRECT', 'read_only': True, 'cache_policy': 'bypass'}

    def snapshot(self, symbol, interval=60):
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        try:
            # One init snapshot, parsed locally into all binary/turbo assets and payouts.
            snap = self._init_snapshot()
            if not isinstance(snap, dict): return {'ok': False, 'reason': 'INIT_SNAPSHOT_TIMEOUT', 'read_only': True}
            assets=[]; payouts={}
            for kind in ('binary','turbo'):
                for _, active in (snap.get(kind, {}).get('actives', {}) or {}).items():
                    name=str(active.get('name','')).split('.')[-1]
                    option=active.get('option',{}).get('profit',{})
                    commission=option.get('commission')
                    item={'symbol':name,'instrument':kind,'open':bool(active.get('enabled')) and not bool(active.get('is_suspended')),'source':'IQ_OPTION_DIRECT','read_only':True}
                    if commission is not None:
                        item['payout']=(100.0-float(commission))/100.0; payouts.setdefault(name,{})[kind]=item['payout']
                    assets.append(item)
            return {'ok': True, 'symbol': symbol, 'realtime': self.realtime_candles(symbol, interval, 10), 'assets': assets, 'payouts': payouts, 'source': 'IQ_OPTION_DIRECT', 'read_only': True}
        except Exception as exc: return {'ok': False, 'reason': f'SNAPSHOT_UNAVAILABLE:{type(exc).__name__}', 'read_only': True}

    def account_balance_readonly(self):
        """Read the balance for the already-selected account mode; never switch modes."""
        with _lock:
            api = self.api
            connected = bool(self.connected and _state.get('status') == 'connected')
        base = {'read_only': True, 'execution_allowed': False,
                'account_mode_changed': False,
                'balance_mode': str(self.balance_mode or 'UNKNOWN').upper(),
                'source': 'IQ_OPTION_DIRECT'}
        if not connected or api is None:
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_NOT_CONNECTED'}
        getter = getattr(api, 'get_balance', None)
        if not callable(getter):
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_BALANCE_METHOD_UNAVAILABLE'}
        amount = _bounded_call(getter, timeout=10)
        if amount is None:
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_BALANCE_READ_FAILED'}
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_BALANCE_INVALID_RESPONSE'}
        currency = None
        currency_getter = getattr(api, 'get_currency', None)
        if callable(currency_getter):
            currency = _bounded_call(currency_getter, timeout=5)
        return {**base, 'ok': True, 'balance': amount,
                'currency': str(currency) if currency else None}

    def account_balance_for_mode(self, requested_mode):
        """Read a requested account-type balance without changing the active mode."""
        mode = str(requested_mode or '').strip().upper()
        type_codes = {'REAL': {1}, 'PRACTICE': {4}, 'TOURNAMENT': {2}}
        if mode not in type_codes:
            return {'ok': False, 'reason': 'UNSUPPORTED_BALANCE_MODE',
                    'read_only': True, 'execution_allowed': False}
        with _lock:
            api = self.api
            connected = bool(self.connected and _state.get('status') == 'connected')
        base = {'read_only': True, 'execution_allowed': False,
                'account_mode_changed': False,
                'balance_mode': mode, 'source': 'IQ_OPTION_DIRECT'}
        if not connected or api is None:
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_NOT_CONNECTED'}
        profile_getter = getattr(api, 'get_profile_ansyc', None)
        balances_getter = getattr(api, 'get_balances', None)
        if not callable(profile_getter) or not callable(balances_getter):
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_BALANCE_METHOD_UNAVAILABLE'}
        profile = _bounded_call(profile_getter, timeout=10)
        if not isinstance(profile, dict):
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_PROFILE_READ_FAILED'}
        profile_rows = profile.get('balances') or []
        wanted_ids = set()
        for item in profile_rows:
            if not isinstance(item, dict):
                continue
            try:
                if int(item.get('type')) in type_codes[mode]:
                    wanted_ids.add(item.get('id'))
            except (TypeError, ValueError):
                continue
        if not wanted_ids:
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_ACCOUNT_MODE_NOT_FOUND'}
        snapshot = _bounded_call(balances_getter, timeout=10)
        rows = snapshot.get('msg', []) if isinstance(snapshot, dict) else []
        matches = []
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or item.get('id') not in wanted_ids:
                continue
            try:
                amount = float(item.get('amount'))
            except (TypeError, ValueError):
                continue
            matches.append({'balance': amount,
                            'currency': str(item.get('currency')) if item.get('currency') else None})
        if not matches:
            return {**base, 'ok': False, 'reason': 'IQ_OPTION_BALANCE_READ_FAILED'}
        return {**base, 'ok': True, 'balances': matches,
                **(matches[0] if len(matches) == 1 else {})}

    def assets(self, instrument='all'):
        if not self.connected or not self.api: return {'ok': False, 'reason': _state.get('reason') or 'IQ_OPTION_CONNECTING', 'read_only': True}
        try:
            # Do not call get_all_open_time/get_all_profit here: either may
            # dereference a None websocket payload and close the session.
            # The init snapshot is the stable, already authenticated catalogue
            # used by payout() and contains active/open state plus commissions.
            kinds = ['forex', 'binary', 'turbo', 'digital'] if instrument == 'all' else [instrument]
            out = []
            snap = self._init_snapshot()
            if isinstance(snap, dict):
                for kind in kinds:
                    section = snap.get(kind) or {}
                    active_map = section.get('actives') if isinstance(section, dict) else {}
                    if not isinstance(active_map, dict):
                        continue
                    for active in active_map.values():
                        if not isinstance(active, dict):
                            continue
                        symbol = str(active.get('name', '')).split('.')[-1]
                        if not symbol:
                            continue
                        option = active.get('option') or {}
                        profit = option.get('profit') if isinstance(option, dict) else {}
                        profit = profit if isinstance(profit, dict) else {}
                        item = {'symbol': symbol, 'instrument': kind,
                                'open': bool(active.get('enabled')) and not bool(active.get('is_suspended')),
                                'source': 'IQ_OPTION_DIRECT', 'read_only': True}
                        if kind in ('binary', 'turbo') and profit.get('commission') is not None:
                            item['payout'] = (100.0 - float(profit['commission'])) / 100.0
                        out.append(item)
            if not out:
                return {'ok': False, 'reason': 'IQ_OPTION_ASSET_CATALOG_EMPTY', 'read_only': True}
            return {'ok': True, 'instrument': instrument, 'assets': out, 'count': len(out), 'source': 'IQ_OPTION_DIRECT', 'read_only': True}
        except Exception as exc: return {'ok': False, 'reason': f'IQ_OPTION_ASSETS_UNAVAILABLE:{type(exc).__name__}:{str(exc)[:120]}', 'read_only': True}

def connection_status():
    with _lock:
        status = dict(_state)
        status['reconnect_attempts'] = _reconnect_attempts
        status['reconnect_failures'] = _reconnect_failures
        status['connect_in_flight'] = _connect_in_flight
        status['next_reconnect_in_seconds'] = (
            None if _connect_in_flight or _next_reconnect_at <= time.time()
            else round(_next_reconnect_at - time.time(), 1))
        return status

