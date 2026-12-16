"""Trap zones (:02/:17/:32/:47) only displace the calculated entry second."""
import unittest

from engines.binary.sniper_timing import (
    ENTRY_SECOND_MAX, ENTRY_SECOND_MIN, TRAP_ZONE_SECONDS,
    avoid_trap_zone, plan_official_entry,
)

EPOCH = 1_800_000_000.0


class AvoidTrapZoneTest(unittest.TestCase):
    def test_each_trap_second_displaces_to_next_valid(self):
        for trap in (17, 32, 47):
            second, displaced = avoid_trap_zone(trap)
            self.assertTrue(displaced)
            self.assertEqual(second, trap + 1)
            self.assertNotIn(second, TRAP_ZONE_SECONDS)

    def test_second_two_displaces_inside_clamp(self):
        # :02 is below the entry clamp, but the helper stays total/safe.
        second, displaced = avoid_trap_zone(2)
        self.assertTrue(displaced)
        self.assertGreaterEqual(second, ENTRY_SECOND_MIN)

    def test_non_trap_second_unchanged(self):
        for second in (5, 18, 33, 42, 50):
            self.assertEqual(avoid_trap_zone(second), (second, False))

    def test_displacement_stays_inside_clamp(self):
        for trap in TRAP_ZONE_SECONDS:
            second, _ = avoid_trap_zone(trap)
            self.assertLessEqual(second, ENTRY_SECOND_MAX)


class PlanOfficialEntryTrapTest(unittest.TestCase):
    def test_calculated_32_displaces_to_33_and_basis_records(self):
        # 42 (anchor) -12 (score>=85) -8 (momentum aligned) +10 (old stream)
        plan = plan_official_entry(epoch=EPOCH, direction="CALL", score=87,
                                   momentum_aligned=True,
                                   stream_age_seconds=120)
        self.assertEqual(plan["entry_second_basis"]["original_second"], 32)
        self.assertTrue(plan["entry_second_basis"]["trap_zone_avoided"])
        self.assertEqual(plan["exact_second"], 33)
        self.assertTrue(plan["valid"])
        self.assertFalse(plan["execution_allowed"])

    def test_non_trap_second_not_displaced(self):
        plan = plan_official_entry(epoch=EPOCH, direction="PUT", score=88,
                                   momentum_aligned=True,
                                   stream_age_seconds=2)
        self.assertNotIn(plan["exact_second"], TRAP_ZONE_SECONDS)
        self.assertFalse(plan["entry_second_basis"]["trap_zone_avoided"])
        self.assertEqual(plan["entry_second_basis"]["original_second"],
                         plan["exact_second"])

    def test_no_plan_ever_lands_on_trap_zone(self):
        for score in (None, 60, 75, 80, 85, 90, 99):
            for momentum in (True, False, None):
                for age in (None, 1, 10, 30, 120):
                    plan = plan_official_entry(
                        epoch=EPOCH, direction="CALL", score=score,
                        momentum_aligned=momentum, stream_age_seconds=age)
                    self.assertNotIn(plan["exact_second"], TRAP_ZONE_SECONDS)
                    self.assertGreaterEqual(plan["exact_second"],
                                            ENTRY_SECOND_MIN)
                    self.assertLessEqual(plan["exact_second"],
                                         ENTRY_SECOND_MAX)


if __name__ == "__main__":
    unittest.main()
