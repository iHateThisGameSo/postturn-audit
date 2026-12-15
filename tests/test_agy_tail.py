import json
import tempfile
import unittest
from pathlib import Path

from postturn_audit.agy_tail import parse_agy_transcript
from postturn_audit.daemon import DaemonOptions, RolloutDaemon
from postturn_audit.store import AuditStore, _canonical, new_audit_id, sha256_text, utc_now


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _fake_audit(snap, _cfg):
    snap["requirements"] = [{"id": "R1", "text": "answer", "must": True, "source": "extracted"}]
    snap["requirements_source"] = "extracted"
    report = {
        "schema_version": "postturn.audit.v0",
        "audit_id": new_audit_id(),
        "turn_id": snap["turn_id"],
        "turn_snapshot_sha256": sha256_text(_canonical(snap)),
        "criteria_version": "criteria-v0.4",
        "created_at": utc_now(),
        "verdict": "pass",
        "confidence": "high",
        "summary": "Clean delivery.",
        "findings": [],
        "checked": ["intent"],
        "unverified": [],
        "recommended_action": "accept",
        "judge": {"name": "test", "runtime": "test", "passes": 2},
        "judge_prompt_sha256": sha256_text("prompt"),
    }
    return snap, report


class AgyTailTests(unittest.TestCase):
    def test_parse_agy_transcript_waits_for_final_response_and_keeps_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "conv-123" / ".system_generated" / "logs" / "transcript.jsonl"
            _write_jsonl(
                transcript,
                [
                    {
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "status": "DONE",
                        "content": "<USER_REQUEST>\nCheck unit tests.\n</USER_REQUEST>",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "model": "gemini-4-neon-medium",
                        "created_at": "2026-12-14T22:00:01Z",
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
                    },
                    {
                        "type": "GENERIC",
                        "status": "DONE",
                        "content": "Command exited with code 0.\n12 passed in 0.4s",
                    },
                ],
            )
            # No final answer yet -> 0 turns
            self.assertEqual(parse_agy_transcript(transcript), [])

            # Append final response without tool_calls
            with transcript.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "model": "gemini-4-neon-medium",
                            "content": "All 12 tests passed.",
                        }
                    )
                    + "\n"
                )
            turns = parse_agy_transcript(transcript)
            self.assertEqual(len(turns), 1)
            t = turns[0]
            self.assertEqual(t.app_name, "Antigravity")
            self.assertEqual(t.provider, "Google")
            self.assertEqual(t.model, "gemini-4-neon-medium")
            self.assertEqual(t.prompt, "Check unit tests.")
            self.assertEqual(t.response, "All 12 tests passed.")
            self.assertEqual(len(t.tool_trace), 1)
            self.assertIn("12 passed", t.tool_trace[0]["result"])
            snap = t.to_snapshot()
            self.assertTrue(snap["capabilities"]["tool_trace"])
            self.assertEqual(snap["app"]["name"], "Antigravity")

    def test_multisource_daemon_audits_codex_and_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_dir = root / "codex"
            agy_dir = root / "agy"
            state_dir = root / "state"
            db_path = root / "audit.db"

            _write_jsonl(
                codex_dir / "rollout-2026-12-14T22-00-00-a.jsonl",
                [
                    {"type": "session_meta", "payload": {"session_id": "cdx-1"}},
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Hi Codex"}},
                    {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": "Hello from Codex"}},
                ],
            )
            _write_jsonl(
                agy_dir / "agy-conv-1" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>Hi AGY</USER_REQUEST>"},
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "content": "Hello from AGY"},
                ],
            )

            opts = DaemonOptions(
                sessions_dir=codex_dir,
                agy_brain_dir=agy_dir,
                sources=("codex", "agy"),
                state_dir=state_dir,
                db_path=db_path,
                backfill=True,
            )
            daemon = RolloutDaemon(opts, audit_fn=_fake_audit)
            res = daemon.poll_once()
            self.assertEqual(res["audited"], 2)
            with AuditStore(db_path) as store:
                apps = {t["app_name"] for t in store.list_turns(10)}
                self.assertEqual(apps, {"Codex", "Antigravity"})

    def test_multiturn_prior_context_grounds_earlier_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "conv-mt" / ".system_generated" / "logs" / "transcript.jsonl"
            _write_jsonl(
                transcript,
                [
                    {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>Budget is US$ 9.91</USER_REQUEST>"},
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "content": "Noted US$ 9.91."},
                    {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>Confirm the amount</USER_REQUEST>"},
                    {"type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "content": "The confirmed amount is US$ 9.91."},
                ],
            )
            turns = parse_agy_transcript(transcript)
            self.assertEqual(len(turns), 2)
            snap1 = turns[1].to_snapshot()
            self.assertIn("US$ 9.91", snap1["metadata"]["artifact_texts"][0])


if __name__ == "__main__":
    unittest.main()
