import json
import unittest
from pathlib import Path

import jsonschema


HASH = "0" * 64


ROOT = Path(__file__).resolve().parents[1]


class SchemaTests(unittest.TestCase):
    def test_turn_schema(self):
        schema = json.loads((ROOT / "schemas/turn.schema.json").read_text())
        sample = {
            "schema_version": "postturn.turn.v0",
            "turn_id": "T-20261214-131700-aaaaaa",
            "captured_at": "2026-12-14T13:17:00+00:00",
            "conversation_id": "test-conversation",
            "turn_index": 0,
            "turn_state": "complete",
            "remote": {"provider": "OpenAI", "model": "ChatGPT", "version": "test"},
            "app": {"name": "ChatGPT", "version": "test"},
            "capture_method": "manual",
            "capabilities": {"tool_trace": False, "artifacts": False, "tests": False},
            "prompt": {"text": "pedido", "sha256": HASH},
            "response": {"text": "resposta", "sha256": HASH},
            "requirements": [{"id": "R1", "text": "responder", "must": True, "source": "user"}],
            "requirements_source": "user",
        }
        jsonschema.validate(sample, schema)

    def test_audit_schema(self):
        schema = json.loads((ROOT / "schemas/audit_report.schema.json").read_text())
        sample = {
            "schema_version": "postturn.audit.v0",
            "audit_id": "A-20261214-131700-aaaaaa",
            "turn_id": "T-20261214-131700-aaaaaa",
            "turn_snapshot_sha256": HASH,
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
            "judge_prompt_sha256": HASH,
        }
        jsonschema.validate(sample, schema)


if __name__ == "__main__":
    unittest.main()
