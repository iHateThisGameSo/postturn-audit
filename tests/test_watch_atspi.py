import io
import json
import unittest
from pathlib import Path

from postturn_audit.watch_atspi import poll_once, turn_key, watch_atspi

FIXTURE = Path(__file__).parent / "fixtures" / "atspi_electron_example.jsonl"


class WatchAtspiTests(unittest.TestCase):
    def test_poll_once_audits_latest_turn_only_once(self):
        calls = []

        def audit(prompt, response):
            calls.append((prompt, response))
            return {"verdict": "warn", "audit_id": "A-1", "summary": "ok"}

        text = FIXTURE.read_text(encoding="utf-8")
        out = io.StringIO()
        key = poll_once(text, None, audit, out=out)
        self.assertIsNotNone(key)
        self.assertEqual(len(calls), 1)
        self.assertIn("pôr do sol", calls[0][0])
        self.assertIn("WARN", out.getvalue())
        self.assertEqual(poll_once(text, key, audit, out=out), key)
        self.assertEqual(len(calls), 1)

    def test_dry_run_does_not_audit(self):
        calls = []
        out = io.StringIO()
        key = poll_once(FIXTURE.read_text(encoding="utf-8"), None, lambda p, r: calls.append(p), out=out, dry_run=True)
        self.assertIsNotNone(key)
        self.assertEqual(calls, [])
        self.assertIn("[dry-run]", out.getvalue())

    def test_streaming_turn_is_deferred(self):
        records = [
            {"path": "/app[1]", "depth": 0, "role": "application", "name": "Codex", "child_count": 2},
            {"path": "/app[1]/0", "depth": 1, "role": "frame", "name": "ChatGPT", "child_count": 2},
            {"path": "/app[1]/0/0", "depth": 2, "role": "paragraph", "name": "", "text": "You said: pergunta antiga"},
            {"path": "/app[1]/0/1", "depth": 2, "role": "paragraph", "name": "", "text": "ChatGPT said: resposta"},
            {"path": "/app[1]/0/2", "depth": 1, "role": "push button", "name": "Stop generating"},
        ]
        calls = []
        key = poll_once("\n".join(json.dumps(r) for r in records), None, lambda p, r: calls.append(p))
        self.assertIsNone(key)
        self.assertEqual(calls, [])

    def test_turn_key_is_stable_and_content_addressed(self):
        a = {"prompt": "p", "response": "r"}
        self.assertEqual(turn_key(a), turn_key(dict(a)))
        self.assertNotEqual(turn_key(a), turn_key({"prompt": "p", "response": "r2"}))

    def test_initial_key_skips_already_saved_turn(self):
        calls = []
        text = FIXTURE.read_text(encoding="utf-8")
        first = poll_once(text, None, lambda p, r: {"verdict": "pass", "audit_id": "A-0", "summary": ""})
        code = watch_atspi(
            once=True,
            initial_key=first,
            audit_fn=lambda p, r: calls.append((p, r)) or {"verdict": "pass"},
            dump_fn=lambda: ({"apps": 1}, text),
            out=io.StringIO(),
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
