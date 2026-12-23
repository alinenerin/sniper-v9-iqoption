"""Reconnect supervision: a hung login must not block recovery forever.

Regression for 2026-12-19/20: api.connect() hung inside the single SDK
worker, so every watchdog reconnect instantly failed with
IQ_OPTION_CONNECT_TIMEOUT and only a manual Render restart recovered
(and it fell again minutes later).
"""
import sys
import threading
import time
import types
import unittest
from unittest import mock

import current_iq
from gateway_health import liveness_payload, readiness_payload


class FakeOption:
    """Stand-in for the SDK client; behaviour set per test class attr."""
    behaviour = 'ok'
    instances = []
    release = threading.Event()

    def __init__(self, email, password):
        FakeOption.instances.append(self)

    def connect(self):
        if FakeOption.behaviour == 'hang':
            FakeOption.release.wait(timeout=5)
            return True, None
        if FakeOption.behaviour == 'fail':
            return False, 'login refused'
        return True, None

    def change_balance(self, mode):
        return True


def make_session():
    session = object.__new__(current_iq.IQOptionReadonly)
    session.email = 'user@example.com'
    session.password = 'secret'
    session.balance_mode = 'PRACTICE'
    session.connected = False
    session.api = None
    return session


class ReconnectSupervisionTests(unittest.TestCase):
    def setUp(self):
        self.saved = {name: getattr(current_iq, name) for name in (
            '_state', '_client', '_connect_generation', '_connect_in_flight',
            '_reconnect_attempts', '_reconnect_failures', '_next_reconnect_at',
            '_memory_collector_started', '_memory_collector_heartbeat',
            'CONNECT_TIMEOUT_SECONDS')}
        current_iq._state = {'status': 'error',
                             'reason': 'IQ_OPTION_CONNECT_TIMEOUT',
                             'connected_at': None}
        current_iq._client = None
        current_iq._connect_generation = 0
        current_iq._connect_in_flight = False
        current_iq._reconnect_attempts = 0
        current_iq._reconnect_failures = 0
        current_iq._next_reconnect_at = 0.0
        current_iq.CONNECT_TIMEOUT_SECONDS = 0.2
        FakeOption.instances = []
        FakeOption.release = threading.Event()
        FakeOption.behaviour = 'ok'
        stable = types.ModuleType('iqoptionapi.stable_api')
        stable.IQ_Option = FakeOption
        self.modules = mock.patch.dict(
            sys.modules, {'iqoptionapi.stable_api': stable,
                          'websocket': types.ModuleType('websocket')})
        self.modules.start()
        self.session = make_session()
        # Collector startup is covered elsewhere; keep this test offline.
        self.session._start_memory_collector = lambda: None
        self.session._start_otc_collector = lambda: None

    def tearDown(self):
        FakeOption.release.set()
        self.modules.stop()
        for name, value in self.saved.items():
            setattr(current_iq, name, value)

    def wait_status(self, status, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if current_iq._state.get('status') == status:
                return True
            time.sleep(0.01)
        return False

    def test_hung_connect_times_out_and_next_attempt_recovers(self):
        FakeOption.behaviour = 'hang'
        self.assertTrue(self.session._schedule_reconnect('TEST', force=True))
        self.assertTrue(self.wait_status('error'))
        self.assertEqual(current_iq._state['reason'],
                         'IQ_OPTION_CONNECT_TIMEOUT')
        self.assertFalse(current_iq._connect_in_flight)
        self.assertEqual(current_iq._reconnect_failures, 1)
        # Backoff armed: an unforced retry is refused for now...
        self.assertFalse(self.session._schedule_reconnect('TEST'))
        # ...but once due (or forced), a fresh client can connect even
        # though the hung login thread is still stuck.
        FakeOption.behaviour = 'ok'
        self.assertTrue(self.session._schedule_reconnect('TEST', force=True))
        self.assertTrue(self.wait_status('connected'))
        self.assertTrue(self.session.connected)
        self.assertEqual(current_iq._reconnect_failures, 0)
        self.assertEqual(len(FakeOption.instances), 2)

    def test_duplicate_reconnect_while_in_flight_is_refused(self):
        FakeOption.behaviour = 'hang'
        current_iq.CONNECT_TIMEOUT_SECONDS = 2.0
        self.assertTrue(self.session._schedule_reconnect('TEST', force=True))
        self.assertFalse(self.session._schedule_reconnect('TEST', force=True))
        self.assertEqual(current_iq._reconnect_attempts, 1)
        FakeOption.release.set()  # let the attempt finish inside this test
        self.assertTrue(self.wait_status('connected'))

    def test_backoff_grows_and_caps(self):
        delays = [current_iq._reconnect_backoff_delay(n) for n in range(1, 8)]
        self.assertEqual(delays, [20.0, 40.0, 80.0, 160.0, 300.0, 300.0, 300.0])

    def test_failed_login_arms_backoff_and_reports_reason(self):
        FakeOption.behaviour = 'fail'
        self.assertTrue(self.session._schedule_reconnect('TEST', force=True))
        deadline = time.monotonic() + 3
        while current_iq._reconnect_failures < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(current_iq._state['reason'], 'login refused')
        status = current_iq.connection_status()
        self.assertEqual(status['reconnect_failures'], 1)
        self.assertIsNotNone(status['next_reconnect_in_seconds'])
        self.assertGreater(status['next_reconnect_in_seconds'], 0)

    def test_schedule_retires_collector_heartbeat(self):
        current_iq._memory_collector_started = True
        current_iq._memory_collector_heartbeat = time.time()
        self.assertTrue(self.session._schedule_reconnect('TEST', force=True))
        self.assertFalse(current_iq._memory_collector_started)
        self.assertIsNone(current_iq._memory_collector_heartbeat)
        self.assertTrue(self.wait_status('connected'))

    def test_reset_sdk_executor_unblocks_after_hung_call(self):
        release = threading.Event()
        self.assertIsNone(current_iq._bounded_call(
            lambda: release.wait(timeout=5), timeout=0.05))
        # Single-flight: next call refused while the hung one runs.
        self.assertIsNone(current_iq._bounded_call(lambda: 'x', timeout=0.05))
        current_iq._reset_sdk_executor()
        try:
            self.assertEqual(
                current_iq._bounded_call(lambda: 'fresh', timeout=1), 'fresh')
        finally:
            release.set()


class DegradedHealthTests(unittest.TestCase):
    def test_error_without_fresh_candles_is_degraded(self):
        candles = {'candles_fresh': False, 'fresh_entries': 0}
        for payload in (liveness_payload(
                {'status': 'error', 'reason': 'IQ_OPTION_CONNECT_TIMEOUT'},
                candles),
                        readiness_payload({'status': 'reconnecting'}, candles)):
            self.assertTrue(payload['degraded'])
            self.assertFalse(payload['ready'])


if __name__ == '__main__':
    unittest.main()
