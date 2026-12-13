import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from football_odds_reporting import classify_result, new_direct, add_outcome, coverage_status, write_report

class ReportingTests(unittest.TestCase):
    def test_outcome_categories_and_totals(self):
        cases = [
            (dict(skipped=True, reason="FIXTURE_KICKOFF_PASSED"), "skipped"),
            (dict(quotes=0, model=None), "no_quotes"),
            (dict(quotes=2, model=None, model_skipped=True, model_skip_reason="MODEL_KICKOFF_PASSED"), "quotes_model_skipped"),
            (dict(quotes=2, model=None), "quotes_no_model"),
            (dict(quotes=3, model=dict(saved_predictions=0, shadow_v4_saved_predictions=1)), "model_zero_predictions"),
            (dict(quotes=4, model=dict(saved_predictions=2)), "predictions_saved"),
        ]
        d = new_direct()
        d["requested"] = len(cases)
        for payload, expected in cases:
            r = classify_result(dict(fixture_id=1, **payload), 1)
            self.assertEqual(r["category"], expected)
            add_outcome(d, r)
        self.assertEqual((d["ok"], d["skipped"], d["quotes"], d["predictions"], d["shadow_predictions"]), (5,1,11,2,1))
        self.assertEqual(coverage_status(d), "PARTIAL")
        self.assertEqual(sum(d["categories"].values()), d["requested"])
        add_outcome(d, {"category": "error"})
        self.assertEqual(coverage_status(d), "INCOMPLETE")

    def test_fail_closed_on_malformed_response(self):
        for result in (None, {}, {"fixture_id": 2, "quotes": 1},
                       {"fixture_id": 1, "quotes": "3"}, {"fixture_id": 1, "quotes": True},
                       {"fixture_id": 1, "quotes": -1}, {"fixture_id": 1, "skipped": "false"},
                       {"fixture_id": 1, "skipped": True, "quotes": 1},
                       {"fixture_id": 1, "quotes": 1, "model": {}},
                       {"fixture_id": 1, "quotes": 0, "model": {"saved_predictions": 1}}):
            with self.subTest(result=result), self.assertRaises((ValueError, KeyError)):
                classify_result(result, 1)

    def test_empty_and_unknown_are_not_successful_coverage(self):
        d = new_direct()
        self.assertEqual(coverage_status(d), "NO_TARGETS")
        d["requested"] = 1
        self.assertEqual(coverage_status(d), "INCOMPLETE")
        add_outcome(d, {"category": "skipped", "reason": "NO_MARKET_SNAPSHOT"})
        self.assertEqual(coverage_status(d), "NO_QUOTES")
        self.assertEqual(d["snapshot_skips"], 1)

    def test_allowlisted_atomic_report_and_lock_busy(self):
        with tempfile.TemporaryDirectory() as td, patch.dict("os.environ", {"GITHUB_RUN_ID":"42","GITHUB_RUN_ATTEMPT":"1"}):
            dest = Path(td)/"report.json"
            summary = {"mode":"discovery","started_at":"start","direct":new_direct(),
                       "discovery":{"api_requests":3,"private":"secret-test"},
                       "error_samples":[{"error":"secret-test"}]}
            r = write_report(dest, summary, "LOCK_BUSY", "end", False)
            self.assertEqual(r["coverage"], "NOT_CONFIRMED")
            self.assertFalse(r["freshness_verified"])
            self.assertEqual(json.loads(dest.read_text()),r)
            self.assertNotIn("secret-test",dest.read_text())
            self.assertFalse(dest.with_name("report.json.tmp").exists())

if __name__ == "__main__":
    unittest.main()
