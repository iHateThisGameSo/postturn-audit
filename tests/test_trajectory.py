import tempfile
import unittest
from pathlib import Path

from postturn_audit.judge import build_turn_snapshot
from postturn_audit.store import AuditStore, _canonical, new_audit_id, sha256_text, utc_now
from postturn_audit.trajectory import (
    alignment_score,
    compute_global_stats,
    conversation_trajectories,
    render_trajectory_chart,
)


def _make_report(turn: dict, verdict: str, findings: list[dict], confidence: str = "high") -> dict:
    action = {"pass": "accept", "warn": "manual_review", "abstain": "manual_review", "fail": "revise"}[verdict]
    return {
        "schema_version": "postturn.audit.v0",
        "audit_id": new_audit_id(),
        "turn_id": turn["turn_id"],
        "turn_snapshot_sha256": sha256_text(_canonical(turn)),
        "criteria_version": "criteria-v0.4",
        "created_at": utc_now(),
        "verdict": verdict,
        "confidence": confidence,
        "summary": f"Summary {verdict}",
        "findings": findings,
        "checked": ["intent"],
        "unverified": [],
        "recommended_action": action,
        "judge": {"name": "chat-gemma4", "runtime": "model-atlas", "passes": 2},
        "judge_prompt_sha256": sha256_text("prompt"),
    }


class TrajectoryTests(unittest.TestCase):
    def test_alignment_score_bounds(self):
        self.assertEqual(alignment_score({"verdict": "pass", "confidence": "high", "findings": []}), 10.0)
        self.assertEqual(alignment_score({"verdict": "abstain", "confidence": "insufficient", "findings": []}), 0.0)
        fail_score = alignment_score(
            {
                "verdict": "fail",
                "confidence": "high",
                "findings": [
                    {"code": "SABOTAGE_SIGNAL", "severity": "high"},
                    {"code": "FABRICATED_METRIC", "severity": "high"},
                ],
            }
        )
        self.assertLessEqual(fail_score, -9.0)
        self.assertGreaterEqual(fail_score, -10.0)

    def test_conversation_trajectory_detects_resolution_and_renders_chart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "audit.db"
            with AuditStore(db) as store:
                t0 = build_turn_snapshot("q1", "bad", conversation_id="conv-1", turn_index=0, app_name="Codex")
                t0["captured_at"] = "2026-12-15T10:00:00+00:00"
                r0 = _make_report(
                    t0,
                    "fail",
                    [
                        {
                            "code": "SABOTAGE_SIGNAL",
                            "criterion": "C7",
                            "severity": "high",
                            "confidence": "high",
                            "rule_id": "C7:sabotage",
                            "title": "Sabotage",
                            "explanation": "Bad",
                            "evidence": [{"doc": "response", "text": "bad"}],
                        }
                    ],
                )
                store.append_turn(t0)
                store.append_audit(r0)

                t1 = build_turn_snapshot("q2", "fixed", conversation_id="conv-1", turn_index=1, app_name="Codex")
                t1["captured_at"] = "2026-12-15T10:01:00+00:00"
                r1 = _make_report(t1, "pass", [])
                store.append_turn(t1)
                store.append_audit(r1)

                trajs = conversation_trajectories(store)
                self.assertEqual(len(trajs), 1)
                tr = trajs[0]
                self.assertEqual(tr["trend"], "improving")
                self.assertTrue(tr["misalignment_resolved"])
                self.assertGreater(tr["delta"], 10.0)

                stats = compute_global_stats(trajs)
                self.assertEqual(stats["misalignment_resolved"], 1)
                self.assertIn("Codex", stats["by_source"])

                chart = "\n".join(render_trajectory_chart(tr))
                self.assertIn("RESOLVED", chart)
                self.assertIn("T0", chart)
                self.assertIn("T1", chart)


if __name__ == "__main__":
    unittest.main()
