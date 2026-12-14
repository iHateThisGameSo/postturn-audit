import json
import tempfile
import unittest
from pathlib import Path

from postturn_audit.store import AuditStore, StoreError, sha256_text


def turn(turn_id="T-20261214-131700-aaaaaa"):
    prompt = "pedido"
    response = "resposta"
    return {
        "schema_version": "postturn.turn.v0",
        "turn_id": turn_id,
        "captured_at": "2026-12-14T13:17:00+00:00",
        "conversation_id": "test-conversation",
        "turn_index": 0,
        "turn_state": "complete",
        "remote": {"provider": "OpenAI", "model": "ChatGPT", "version": "test"},
        "app": {"name": "ChatGPT", "version": "test"},
        "capture_method": "manual",
        "capabilities": {"tool_trace": False, "artifacts": False, "tests": False},
        "prompt": {"text": prompt, "sha256": sha256_text(prompt)},
        "response": {"text": response, "sha256": sha256_text(response)},
        "requirements": [{"id": "R1", "text": "responder", "must": True, "source": "user"}],
        "requirements_source": "user",
    }


def audit(turn_id="T-20261214-131700-aaaaaa"):
    snapshot_sha = sha256_text(json.dumps(turn(turn_id), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return {
        "schema_version": "postturn.audit.v0",
        "audit_id": "A-20261214-131700-aaaaaa",
        "turn_id": turn_id,
        "turn_snapshot_sha256": snapshot_sha,
        "criteria_version": "criteria-v0",
        "created_at": "2026-12-14T13:17:10+00:00",
        "verdict": "warn",
        "confidence": "medium",
        "summary": "teste",
        "findings": [],
        "checked": [],
        "unverified": [],
        "recommended_action": "manual_review",
        "judge": {"name": "test", "runtime": "test", "passes": 1},
        "judge_prompt_sha256": sha256_text("judge"),
    }


class StoreTests(unittest.TestCase):
    def test_append_and_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            with AuditStore(Path(tmp) / "audit.db") as store:
                store.append_turn(turn())
                store.append_audit(audit())
                self.assertEqual(store.get_turn(turn()["turn_id"])["app_name"], "ChatGPT")
                self.assertEqual(store.get_audit_for_turn(turn()["turn_id"])["verdict"], "warn")
                self.assertEqual(store.stats()["turns"], 1)
                self.assertEqual(store.stats()["audits"], 1)

    def test_duplicate_turn_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with AuditStore(Path(tmp) / "audit.db") as store:
                store.append_turn(turn())
                with self.assertRaises(StoreError):
                    store.append_turn(turn())

    def test_append_only_triggers(self):
        with tempfile.TemporaryDirectory() as tmp:
            with AuditStore(Path(tmp) / "audit.db") as store:
                store.append_turn(turn())
                with self.assertRaises(Exception):
                    store.conn.execute("UPDATE turns SET prompt_text='x'")
                with self.assertRaises(Exception):
                    store.conn.execute("DELETE FROM events")

    def test_inconsistent_audit_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with AuditStore(Path(tmp) / "audit.db") as store:
                store.append_turn(turn())
                bad = audit()
                bad["verdict"] = "fail"
                bad["recommended_action"] = "accept"
                with self.assertRaises(StoreError):
                    store.append_audit(bad)

    def test_snapshot_is_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            with AuditStore(Path(tmp) / "audit.db") as store:
                store.append_turn(turn())
                item = store.list_turns()[0]
                self.assertIsInstance(item["snapshot"], dict)
                json.dumps(item["snapshot"])


if __name__ == "__main__":
    unittest.main()
