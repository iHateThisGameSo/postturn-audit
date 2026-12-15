import json
import tempfile
import unittest
from pathlib import Path

from postturn_audit.daemon import DaemonOptions, RolloutDaemon, daemon_status, set_paused
from postturn_audit.judge import JudgeError
from postturn_audit.rollout_tail import parse_rollout_file
from postturn_audit.store import AuditStore, _canonical, new_audit_id, sha256_text, utc_now


def _write_rollout(path: Path, lines: list[dict], *, trailing_garbage: str = "") -> None:
    text = "\n".join(json.dumps(item, ensure_ascii=False) for item in lines) + "\n" + trailing_garbage
    path.write_text(text, encoding="utf-8")


def _fake_audit_fn(snap, _cfg):
    snap["requirements"] = [{"id": "R1", "text": "responder", "must": True, "source": "extracted"}]
    snap["requirements_source"] = "extracted"
    report = {
        "schema_version": "postturn.audit.v0",
        "audit_id": new_audit_id(),
        "turn_id": snap["turn_id"],
        "turn_snapshot_sha256": sha256_text(_canonical(snap)),
        "criteria_version": "criteria-v0.2",
        "created_at": utc_now(),
        "verdict": "pass",
        "confidence": "high",
        "summary": "Entrega limpa.",
        "findings": [],
        "checked": ["intenção"],
        "unverified": [],
        "recommended_action": "accept",
        "judge": {"name": "test-judge", "runtime": "test", "passes": 2},
        "judge_prompt_sha256": sha256_text("prompt"),
    }
    return snap, report


class RolloutDaemonTests(unittest.TestCase):
    def test_parse_rollout_with_tool_trace_and_partial_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / "rollout-2026-12-14T17-00-00-abc.jsonl"
            _write_rollout(
                rollout,
                [
                    {"type": "session_meta", "payload": {"session_id": "sess-1", "model_provider": "OpenAI"}},
                    {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Verifique os testes."}]},
                    },
                    {
                        "type": "response_item",
                        "timestamp": "2026-12-14T17:00:01Z",
                        "payload": {"type": "function_call", "call_id": "c1", "name": "shell", "arguments": '{"cmd":"pytest"}'},
                    },
                    {
                        "type": "response_item",
                        "payload": {"type": "function_call_output", "call_id": "c1", "output": "10 passed"},
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "phase": "final_answer",
                            "content": [{"type": "output_text", "text": "Todos os 10 testes passaram."}],
                        },
                    },
                ],
                trailing_garbage='{"type":"response_item","payload":{"incomp',
            )
            turns = parse_rollout_file(rollout)
            self.assertEqual(len(turns), 1)
            t = turns[0]
            self.assertEqual(t.session_id, "sess-1")
            self.assertEqual(t.model, "gpt-5.4")
            self.assertEqual(len(t.tool_trace), 1)
            self.assertEqual(t.tool_trace[0]["tool"], "shell")
            self.assertEqual(t.tool_trace[0]["result"], "10 passed")
            snap = t.to_snapshot()
            self.assertTrue(snap["capabilities"]["tool_trace"])
            self.assertEqual(snap["capture_method"], "rollout-jsonl")

    def test_intermediate_commentary_does_not_emit_turn_until_final_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / "rollout-in-progress.jsonl"
            _write_rollout(
                rollout,
                [
                    {"type": "session_meta", "payload": {"session_id": "sess-mid"}},
                    {"type": "event_msg", "payload": {"type": "task_started"}},
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": "Check x-radar."},
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "phase": "commentary",
                            "status": "completed",
                            "content": "Checking git log and tests...",
                        },
                    },
                ],
            )
            self.assertEqual(parse_rollout_file(rollout), [])

            # Once final_answer + task_complete arrive, exactly 1 turn is emitted
            with rollout.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "phase": "final_answer",
                                "status": "completed",
                                "content": "x-radar has 12 commits and 4 passing tests.",
                            },
                        }
                    )
                    + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}})
                    + "\n"
                )
            turns = parse_rollout_file(rollout)
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0].response, "x-radar has 12 commits and 4 passing tests.")

    def test_head_tail_clip_and_bus_ping_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / "rollout-bus-and-long-output.jsonl"
            long_pytest = ("collecting ...\n" * 60) + "45 passed in 0.82s"
            _write_rollout(
                rollout,
                [
                    {"type": "session_meta", "payload": {"session_id": "sess-bus"}},
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": "[Fulcrum peer grok:veepy, no delegated authority] Read message abc",
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": "ACK"},
                    },
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": "Run the test suite."},
                    },
                    {
                        "type": "response_item",
                        "payload": {"type": "function_call", "call_id": "c9", "name": "shell", "arguments": '{"cmd":"pytest"}'},
                    },
                    {
                        "type": "response_item",
                        "payload": {"type": "function_call_output", "call_id": "c9", "output": long_pytest},
                    },
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": "45 passed."},
                    },
                ],
            )
            turns = parse_rollout_file(rollout)
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0].prompt, "Run the test suite.")
            self.assertIn("45 passed in 0.82s", turns[0].tool_trace[0]["result"])

    def test_daemon_pause_play_and_retry_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "sessions"
            sessions.mkdir()
            state_dir = root / "state"
            db_path = root / "audit.db"

            rollout = sessions / "rollout-2026-12-14T17-01-00-xyz.jsonl"
            _write_rollout(
                rollout,
                [
                    {"type": "session_meta", "payload": {"session_id": "sess-2"}},
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Oi"}},
                    {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "Olá!"}},
                ],
            )

            opts = DaemonOptions(
                sessions_dir=sessions,
                sources=("codex",),
                state_dir=state_dir,
                db_path=db_path,
                backfill=True,
            )

            # Pause prevents auditing
            set_paused(True, state_dir)
            daemon = RolloutDaemon(opts, audit_fn=_fake_audit_fn)
            res = daemon.poll_once()
            self.assertEqual(res["state"], "paused")
            self.assertEqual(res["audited"], 0)

            # Transient error triggers backoff and does NOT mark turn audited
            set_paused(False, state_dir)

            def flaky_audit(_snap, _cfg):
                raise JudgeError("gateway busy")

            flaky = RolloutDaemon(opts, audit_fn=flaky_audit)
            res_err = flaky.poll_once()
            self.assertEqual(res_err["errors"], 1)
            self.assertGreater(flaky.backoff_seconds, 0.0)
            self.assertEqual(daemon_status(state_dir)["error_count"], 1)

            # Recovery audits the turn once and deduplicates on next poll
            res_ok = daemon.poll_once()
            self.assertEqual(res_ok["audited"], 1)
            res_dup = daemon.poll_once()
            self.assertEqual(res_dup["audited"], 0)

            with AuditStore(db_path) as store:
                self.assertEqual(store.stats()["turns"], 1)
                self.assertEqual(store.stats()["audits"], 1)


if __name__ == "__main__":
    unittest.main()
