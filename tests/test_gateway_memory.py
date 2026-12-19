import time
import unittest

from gateway_memory import (ALL_SYMBOLS, CandleMemory, last_closed_age)


def rows(interval, count, now):
    start = int(now // interval) * interval - count * interval
    return [{'timestamp': start + i * interval, 'open': 1.0, 'high': 1.1,
             'low': 0.9, 'close': 1.05, 'volume': 1} for i in range(count)]


class GatewayMemoryTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.mem = CandleMemory({})

    def test_universe_is_10_real_plus_10_otc(self):
        self.assertEqual(len(ALL_SYMBOLS), 20)
        self.assertEqual(sum(s.endswith('-OTC') for s in ALL_SYMBOLS), 10)

    def test_fresh_deep_window_is_servable(self):
        self.mem.put('EURUSD-OTC', 60, rows(60, 200, self.now), now=self.now)
        servable, age = self.mem.servable('EURUSD-OTC', 60, 120, now=self.now)
        self.assertEqual(len(servable), 200)
        self.assertLessEqual(age, 90)

    def test_stale_window_is_not_served(self):
        old = self.now - 600
        self.mem.put('EURUSD-OTC', 60, rows(60, 200, old), now=old)
        servable, age = self.mem.servable('EURUSD-OTC', 60, 120, now=self.now)
        self.assertEqual(servable, [])
        self.assertGreater(age, 90)

    def test_shallow_window_is_not_served_and_is_due(self):
        self.mem.put('EURUSD', 60, rows(60, 50, self.now), now=self.now)
        servable, _ = self.mem.servable('EURUSD', 60, 120, now=self.now)
        self.assertEqual(servable, [])
        self.assertTrue(self.mem.due('EURUSD', 60, 120, now=self.now))

    def test_due_only_after_refresh_interval(self):
        self.mem.put('EURUSD', 60, rows(60, 200, self.now), now=self.now)
        self.assertFalse(self.mem.due('EURUSD', 60, 120, now=self.now + 10))
        self.assertTrue(self.mem.due('EURUSD', 60, 120, now=self.now + 50))

    def test_memory_is_capped(self):
        self.mem.put('EURUSD', 60, rows(60, 900, self.now), now=self.now)
        self.assertLessEqual(len(self.mem.get('EURUSD', 60)), 400)

    def test_last_closed_age_ignores_forming_candle(self):
        data = rows(60, 10, self.now)
        forming = int(self.now // 60) * 60
        data.append({'timestamp': forming, 'open': 1, 'high': 1, 'low': 1,
                     'close': 1, 'volume': 0})
        age = last_closed_age(data, 60, now=self.now)
        self.assertAlmostEqual(age, self.now - forming, places=3)

    def test_status_reports_entries_honestly(self):
        status = self.mem.status(now=self.now)
        self.assertEqual(status['entries_with_data'], 0)
        self.assertTrue(status['read_only'])
        self.assertFalse(status['execution_allowed'])


if __name__ == '__main__':
    unittest.main()


class GatewayMemoryResilienceTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.mem = CandleMemory({})

    def test_failure_backoff_skips_entry_then_retries(self):
        self.assertTrue(self.mem.due('EURUSD-OTC', 60, 120, now=self.now))
        backoff = self.mem.record_failure('EURUSD-OTC', 60, 'EMPTY_RESPONSE',
                                          now=self.now)
        self.assertEqual(backoff, 5.0)
        # Collector skips it during backoff; other entries stay due.
        self.assertFalse(self.mem.due('EURUSD-OTC', 60, 120, now=self.now + 1))
        self.assertTrue(self.mem.due('GBPUSD-OTC', 60, 120, now=self.now + 1))
        self.assertTrue(self.mem.due('EURUSD-OTC', 60, 120, now=self.now + 6))

    def test_backoff_grows_and_caps(self):
        backoffs = [self.mem.record_failure('EURUSD', 60, 'EMPTY_RESPONSE',
                                            now=self.now + i)
                    for i in range(8)]
        self.assertEqual(backoffs[:4], [5.0, 10.0, 20.0, 40.0])
        self.assertEqual(backoffs[-1], 120.0)

    def test_success_clears_failure_state(self):
        self.mem.record_failure('EURUSD', 60, 'EMPTY_RESPONSE', now=self.now)
        self.mem.put('EURUSD', 60, rows(60, 200, self.now), now=self.now)
        status = self.mem.status(now=self.now)['entries']['EURUSD:60']
        self.assertEqual(status['consecutive_failures'], 0)
        self.assertIsNone(status['last_error'])
        self.assertIsNone(status['retry_in_seconds'])

    def test_health_reports_fresh_stale_empty_honestly(self):
        self.mem.put('EURUSD-OTC', 60, rows(60, 200, self.now), now=self.now)
        old = self.now - 3600
        self.mem.put('GBPUSD-OTC', 60, rows(60, 200, old), now=old)
        health = self.mem.health(now=self.now)
        self.assertTrue(health['candles_fresh'])
        self.assertEqual(health['fresh_entries'], 1)
        self.assertEqual(health['stale_entries'], 1)
        self.assertEqual(health['empty_entries'], 38)
        self.assertEqual(health['total_entries'], 40)

    def test_health_no_fresh_candles(self):
        health = self.mem.health(now=self.now)
        self.assertFalse(health['candles_fresh'])
        self.assertIsNone(health['freshest_last_closed_age_seconds'])
