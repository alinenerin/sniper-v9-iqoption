import unittest
from scripts.fast_market_lane import fetch_fast_pair, m1_fresh_enough

NOW = 1_800_000_030.0  # 30s into a minute bucket

def rows(latest_ts, n=120):
    return [{'timestamp': latest_ts - 60 * i} for i in range(n)][::-1]

class M1FreshEnoughTests(unittest.TestCase):
    def test_forming_candle_appended_is_not_stale(self):
        # Provider appends the forming candle (opened at NOW-30, closes in
        # 30s). Previous latest-row check rejected this as stale.
        self.assertTrue(m1_fresh_enough(rows(NOW - 30), 90, NOW))

    def test_last_closed_only_is_fresh(self):
        self.assertTrue(m1_fresh_enough(rows(NOW - 90), 90, NOW))

    def test_truly_old_closed_candle_is_stale(self):
        self.assertFalse(m1_fresh_enough(rows(NOW - 300), 90, NOW))

    def test_observation_time_not_wall_clock(self):
        # Pair fetched early in a serial collection stays valid when judged
        # at its own observation time.
        observed = NOW
        self.assertTrue(m1_fresh_enough(rows(observed - 90), 90, observed))

    def test_empty_is_not_fresh(self):
        self.assertFalse(m1_fresh_enough([], 90, NOW))

class FetchPhaseTests(unittest.TestCase):
    def test_keys_limits_calls_to_one_timeframe(self):
        calls = []
        def fake_get(path, timeout=None, attempts=None):
            calls.append(path)
            return {'candles': rows(NOW - 30), 'source': 'X', 'cache_used': False, 'fresh': True}
        data, errors = fetch_fast_pair('EURUSD-OTC', fake_get, keys=('m5',))
        self.assertEqual(len(calls), 1)
        self.assertIn('interval=300', calls[0])
        self.assertTrue(data['m5']['candles'])
        self.assertEqual(errors, {})

if __name__ == '__main__':
    unittest.main()
