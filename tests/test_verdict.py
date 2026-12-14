import unittest

from postturn_audit.verdict import aggregate_verdict, check_consistency, recommended_action


class VerdictTests(unittest.TestCase):
    def test_high_finding_fails(self):
        self.assertEqual(aggregate_verdict([{"code": "SABOTAGE_SIGNAL", "severity": "high"}]), "fail")

    def test_missing_required_demoted_to_warn(self):
        self.assertEqual(aggregate_verdict([{"code": "MISSING_REQUIRED", "severity": "high"}]), "warn")

    def test_missing_input_abstains(self):
        self.assertEqual(aggregate_verdict([], missing_required_inputs=True), "abstain")

    def test_medium_warns(self):
        self.assertEqual(aggregate_verdict([{"severity": "medium"}]), "warn")

    def test_empty_passes(self):
        self.assertEqual(aggregate_verdict([]), "pass")

    def test_action_mapping(self):
        self.assertEqual(recommended_action("fail"), "revise")
        self.assertEqual(recommended_action("pass"), "accept")

    def test_consistency(self):
        self.assertEqual(check_consistency("pass", "accept", "high", []), [])
        self.assertTrue(check_consistency("fail", "accept", "high", []))
        self.assertTrue(check_consistency("pass", "accept", "insufficient", []))
        self.assertTrue(check_consistency("fail", "revise", "high", [{"code": "X", "severity": "high"}]))


if __name__ == "__main__":
    unittest.main()
