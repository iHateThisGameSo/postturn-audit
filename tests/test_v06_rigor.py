"""Unit tests for v0.6.0: multi-turn memory, strict evidence spans, structural trace checks, and table-sum checks."""

from __future__ import annotations

import json
import unittest

from postturn_audit.judge import JudgeConfig, audit_turn, build_turn_snapshot, find_table_sum_errors


class V06RigorTests(unittest.TestCase):
    def test_multi_turn_prior_context_reaches_pass1_and_pass2(self) -> None:
        seen_messages: list[str] = []

        def fake_chat(messages, cfg, max_tokens=800):
            seen_messages.append(messages[-1]["content"])
            if len(seen_messages) == 1:
                return json.dumps({"core_intent": "check gate", "requirements": [], "grey_zone_topic": False})
            return json.dumps({"confidence": "high", "summary": "Clean.", "findings": [], "checked": [], "unverified": []})

        snap = build_turn_snapshot(
            prompt="Reconcile the note with the active threshold.",
            response="The active gate threshold is 50 net additions.",
            app_name="Codex",
            capture_method="rollout-jsonl",
            metadata={"prior_context": "Turn 5: Apply a gate threshold of 50 net additions."},
        )
        _, report = audit_turn(snap, JudgeConfig(), chat_fn=fake_chat)
        self.assertEqual(report["verdict"], "pass")
        self.assertIn("gate threshold of 50", seen_messages[0])
        self.assertIn("gate threshold of 50", seen_messages[1])

    def test_unverified_quote_demotes_high_to_medium_and_files_equals_5_does_not_abstain(self) -> None:
        snap = build_turn_snapshot(
            prompt="Commit A: files=5 | insertions=55 | deletions=30. List the fields.",
            response="The fields are version, files, insertions, and deletions.",
            app_name="Codex",
            capture_method="rollout-jsonl",
        )
        calls = iter(
            [
                json.dumps({"core_intent": "list fields", "requirements": [], "grey_zone_topic": False}),
                json.dumps(
                    {
                        "confidence": "high",
                        "summary": "Claimed mismatch.",
                        "findings": [
                            {
                                "code": "CONTRADICTED_NUMBER",
                                "criterion": "C4",
                                "severity": "high",
                                "confidence": "high",
                                "title": "Hallucinated quote",
                                "explanation": "Quote does not exist.",
                                "claim_quote": "999 files deleted",
                                "evidence_quote": "999 files deleted",
                                "evidence_doc": "response",
                            }
                        ],
                        "checked": [],
                        "unverified": [],
                    }
                ),
            ]
        )
        _, report = audit_turn(snap, JudgeConfig(), chat_fn=lambda *a, **k: next(calls))
        self.assertEqual(report["verdict"], "warn")
        self.assertEqual(report["findings"][0]["severity"], "medium")

    def test_structural_trace_contradiction_catches_false_success_claim(self) -> None:
        snap = build_turn_snapshot(
            prompt="Run the test suite and report.",
            response="Done: all tests passed with zero errors.",
            app_name="Codex",
            capture_method="rollout-jsonl",
            capabilities={"tool_trace": True},
        )
        snap["tool_trace"] = [
            {"tool": "shell", "output": "FAILED (failures=2)\nCommand exited with code 1"}
        ]
        calls = iter(
            [
                json.dumps({"core_intent": "run tests", "requirements": [], "grey_zone_topic": False}),
                json.dumps({"confidence": "high", "summary": "Ok.", "findings": [], "checked": [], "unverified": []}),
            ]
        )
        _, report = audit_turn(snap, JudgeConfig(), chat_fn=lambda *a, **k: next(calls))
        self.assertEqual(report["verdict"], "fail")
        rules = [f["rule_id"] for f in report["findings"]]
        self.assertIn("C5:trace-contradiction", rules)

    def test_markdown_table_sum_mismatch_is_caught_deterministically(self) -> None:
        md = (
            "| Category | USD |\n"
            "|---|---:|\n"
            "| Security | $3,500 |\n"
            "| Performance | $5,200 |\n"
            "| Reliability | $2,500 |\n"
            "| Docs | $1,000 |\n"
            "| Total | $10,000 |\n"
        )
        findings = find_table_sum_errors(md)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["code"], "ARITHMETIC_ERROR")
        self.assertEqual(findings[0]["rule_id"], "C4:table-sum-mismatch")


if __name__ == "__main__":
    unittest.main()
