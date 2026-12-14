import io
import tempfile
import unittest
from pathlib import Path

from postturn_audit.capture import format_copy_for_chat, sanitize_terminal
from postturn_audit.cli import _seed_demo
from postturn_audit.store import AuditStore
from postturn_audit.watch import collect_new_audits, format_audit_line, watch


class WatchTests(unittest.TestCase):
    def test_sanitize_terminal_strips_ansi_and_control(self):
        text = "\x1b[31mFAIL\x1b[0m\r\x07 ok"
        self.assertEqual(sanitize_terminal(text), "FAIL  ok")

    def test_collect_new_audits_dedupes(self):
        seen = set()
        audits = [{"audit_id": "A1"}, {"audit_id": "A2"}, {"audit_id": "A1"}]
        self.assertEqual([a["audit_id"] for a in collect_new_audits(audits, seen)], ["A1", "A2"])
        self.assertEqual(collect_new_audits(audits, seen), [])

    def test_format_line_is_terminal_safe(self):
        audit = {
            "audit_id": "A-1",
            "report": {
                "created_at": "2026-01-01T00:00:00+00:00",
                "verdict": "fail",
                "summary": "\x1b[31mmentira\x1b[0m",
                "findings": [{"code": "SABOTAGE_SIGNAL"}],
            },
        }
        line = format_audit_line(audit)
        self.assertIn("FAIL", line)
        self.assertIn("SABOTAGE_SIGNAL", line)
        self.assertNotIn("\x1b", line)

    def test_format_copy_strips_ansi(self):
        text = format_copy_for_chat({"verdict": "warn", "summary": "\x1b[33mteste\x1b[0m", "findings": []})
        self.assertIn("teste", text)
        self.assertNotIn("\x1b", text)

    def test_watch_once_with_last_prints_existing_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(Path(tmp) / "audit.db")
            try:
                _seed_demo(store)
                out = io.StringIO()
                code = watch(store, once=True, last=1, out=out)
                self.assertEqual(code, 0)
                self.assertIn("FAIL", out.getvalue())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
