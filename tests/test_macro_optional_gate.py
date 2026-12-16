from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class OptionalMacroWorkflowTests(unittest.TestCase):
    def test_macro_feed_never_aborts_market_scan(self):
        workflow = (ROOT / ".github/workflows/unified_readonly_scan.yml").read_text()
        self.assertNotIn("FRESH_MACRO_REQUIRED_FOR_REAL_MARKET_SCAN", workflow)
        self.assertIn("continue-on-error: true", workflow)
        self.assertIn("scan continues without DXY/VIX", workflow)
        self.assertIn("macro_context=advisory_only", workflow)

    def test_market_fetch_and_analysis_still_run(self):
        workflow = (ROOT / ".github/workflows/unified_readonly_scan.yml").read_text()
        self.assertIn("python scripts/fetch_market_gateway.py", workflow)
        self.assertIn("Run intelligence modules in parallel (read-only)", workflow)
        self.assertIn("execution_allowed", workflow)
        self.assertIn("read_only", workflow)


if __name__ == "__main__":
    unittest.main()
