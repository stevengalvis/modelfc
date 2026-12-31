import json
import unittest

from modelfc.offline_reports import report
from tests.test_epl_timing_report import window


class OfflineReportsTests(unittest.TestCase):
    def test_saved_views(self):
        data = dict(early=window("early"), late=window("late", price=1.85))
        result = report("timing", json.dumps(data))
        self.assertTrue(result["historical_only"])
        self.assertEqual(result["price_changes"]["improved"], 1)

    def test_credit_input(self):
        rows = [dict(competition=code, fixture_id=code + "-1", kickoff="2027-01-01T20:00Z",
                     bookmaker="draftkings", at="2027-01-01T18:30:45Z", window="early")
                for code in ("E0", "E1")]
        data = dict(month="2027-01", due=rows, entitlements={"draftkings": ["E0", "E1"]},
                    shared_remaining=180, provider_remaining=None, preparation_requests=2,
                    protected_requests=144)
        result = report("credits", json.dumps(data))
        self.assertEqual(result["requests_saved"], 1)
        self.assertEqual(result["status"], "HOLD")
        self.assertFalse(result["authorized"])
        rows[0]["at"] = "2027-01-01T18:30:45"
        with self.assertRaises(ValueError):
            report("credits", json.dumps(data))

    def test_duplicate_fields_rejected(self):
        with self.assertRaises(ValueError):
            report("credits", '{"due":[],"due":[]}')
