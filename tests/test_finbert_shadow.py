"""Offline tests for FinBERT shadow comparison (pure functions)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.finbert_shadow import compare_shadow, shadow_unavailable


def _labels(*pairs):
    return [{"label": label, "score": score, "text": f"headline {i}"}
            for i, (label, score) in enumerate(pairs)]


class FinbertShadowTests(unittest.TestCase):
    def test_full_agreement(self):
        primary = _labels(("positive", 0.9), ("negative", 0.8))
        shadow = _labels(("Positive", 0.85), ("negative", 0.7))
        result = compare_shadow(primary, shadow)
        self.assertEqual(result["shadow_status"], "ok")
        self.assertEqual(result["compared"], 2)
        self.assertEqual(result["agreements"], 2)
        self.assertEqual(result["agreement_rate"], 1.0)
        self.assertTrue(all(h["agree"] for h in result["headlines"]))

    def test_partial_divergence(self):
        primary = _labels(("positive", 0.9), ("neutral", 0.6),
                          ("negative", 0.8))
        shadow = _labels(("positive", 0.8), ("positive", 0.55),
                         ("negative", 0.75))
        result = compare_shadow(primary, shadow)
        self.assertEqual(result["agreements"], 2)
        self.assertAlmostEqual(result["agreement_rate"], 2 / 3, places=6)
        self.assertFalse(result["headlines"][1]["agree"])
        self.assertEqual(result["headlines"][1]["primary_label"], "neutral")
        self.assertEqual(result["headlines"][1]["shadow_label"], "positive")

    def test_unavailable_when_no_labels(self):
        for primary, shadow in (([], []), (_labels(("positive", 0.9)), []),
                                (None, None)):
            result = compare_shadow(primary, shadow)
            self.assertEqual(result["shadow_status"], "unavailable")
            self.assertEqual(result["compared"], 0)
            self.assertIsNone(result["agreement_rate"])

    def test_shadow_unavailable_block(self):
        result = shadow_unavailable("OSError: model not found")
        self.assertEqual(result["shadow_status"], "unavailable")
        self.assertIn("OSError", result["reason"])
        self.assertTrue(result["read_only"])
        self.assertFalse(result["execution_allowed"])


if __name__ == "__main__":
    unittest.main()
