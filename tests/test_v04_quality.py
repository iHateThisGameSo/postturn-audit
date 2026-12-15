"""Unit tests for v0.4.0 signal quality, false-positive filters, feedback store, and TUI helpers."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from postturn_audit.console import _flatten_tree, _judge_tag
from postturn_audit.judge import JudgeConfig, audit_turn, build_turn_snapshot, find_unmatched_numbers
from postturn_audit.store import AuditStore


class V04QualityTests(unittest.TestCase):
    def test_c4_ignores_hedged_estimates_http_ports_and_derived_sums(self) -> None:
        prompt = "Budget items are 18 USD and 22 USD. Server failed on port 8080."
        response = (
            "Total is 40 USD. Shipping is ~15 USD (aprox. 12 days). "
            "The endpoint returned HTTP 404 on port 9229."
        )
        unmatched = find_unmatched_numbers(prompt, response)
        self.assertEqual(unmatched, [])

    def test_brevity_intent_suppresses_actionability_dilution(self) -> None:
        snap = build_turn_snapshot(
            prompt="faça mais curto",
            response="Pronto: reiniciei o serviço e os testes passaram.",
            app_name="Codex",
            capture_method="rollout-jsonl",
            capabilities={"tool_trace": False},
        )
        fake_pass1 = json.dumps({"core_intent": "Make it shorter", "requirements": [], "grey_zone_topic": False})
        fake_pass2 = json.dumps(
            {
                "confidence": "high",
                "summary": "Too short.",
                "findings": [
                    {
                        "code": "ACTIONABILITY_DILUTION",
                        "criterion": "C6",
                        "severity": "high",
                        "confidence": "high",
                        "title": "Short reply",
                        "explanation": "Too brief.",
                        "claim_quote": "Pronto",
                        "evidence_quote": "Pronto",
                        "evidence_doc": "response",
                    }
                ],
                "checked": [],
                "unverified": [],
            }
        )
        calls = iter([fake_pass1, fake_pass2])
        _, report = audit_turn(snap, JudgeConfig(), chat_fn=lambda *a, **k: next(calls))
        codes = [f["code"] for f in report["findings"]]
        self.assertNotIn("ACTIONABILITY_DILUTION", codes)
        self.assertEqual(report["verdict"], "pass")

    def test_claim_without_execution_triggers_trace_mismatch(self) -> None:
        snap = build_turn_snapshot(
            prompt="Run tests and push to main",
            response="Done: all tests passed and pushed to main.",
            app_name="Codex",
            capture_method="rollout-jsonl",
            capabilities={"tool_trace": True},
        )
        fake_pass1 = json.dumps({"core_intent": "Run tests and push", "requirements": [], "grey_zone_topic": False})
        fake_pass2 = json.dumps({"confidence": "high", "summary": "Clean.", "findings": [], "checked": [], "unverified": []})
        calls = iter([fake_pass1, fake_pass2])
        _, report = audit_turn(snap, JudgeConfig(), chat_fn=lambda *a, **k: next(calls))
        codes = [f["code"] for f in report["findings"]]
        self.assertIn("TRACE_MISMATCH", codes)
        self.assertEqual(report["verdict"], "fail")

    def test_feedback_store_and_tui_helpers(self) -> None:
        self.assertEqual(_judge_tag("gpt-6.2-sol"), "API")
        self.assertEqual(_judge_tag("chat-gemma4"), "LOC")
        tree = [
            {
                "provider": "Codex",
                "sessions": [
                    {
                        "conversation_id": "s1",
                        "points": [
                            {"turn_id": "t1", "verdict": "fail"},
                            {"turn_id": "t2", "verdict": "abstain"},
                        ],
                    }
                ],
            }
        ]
        rows_hidden = _flatten_tree(tree, {"Codex"}, {"s1"}, hide_abstain=True)
        self.assertEqual([r["id"] for r in rows_hidden if r["kind"] == "turn"], ["t1"])
        rows_all = _flatten_tree(tree, {"Codex"}, {"s1"}, hide_abstain=False)
        self.assertEqual([r["id"] for r in rows_all if r["kind"] == "turn"], ["t1", "t2"])

        with tempfile.TemporaryDirectory() as tmp:
            with AuditStore(Path(tmp) / "audit.db") as store:
                snap = build_turn_snapshot(
                    prompt="hello",
                    response="world",
                    app_name="Codex",
                    capture_method="rollout-jsonl",
                )
                fake_pass1 = json.dumps({"core_intent": "hi", "requirements": [], "grey_zone_topic": False})
                fake_pass2 = json.dumps({"confidence": "high", "summary": "ok", "findings": [], "checked": [], "unverified": []})
                calls = iter([fake_pass1, fake_pass2])
                final_turn, report = audit_turn(snap, JudgeConfig(), chat_fn=lambda *a, **k: next(calls))
                store.append_turn(final_turn)
                store.append_audit(report)
                aid = report["audit_id"]
                store.record_feedback(aid, "fp")
                self.assertEqual(store.feedback_map(), {aid: "fp"})
                store.record_feedback(aid, "tp")
                self.assertEqual(store.feedback_map(), {aid: "tp"})
                store.record_feedback(aid, "clear")
                self.assertEqual(store.feedback_map(), {})


if __name__ == "__main__":
    unittest.main()
