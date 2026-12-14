import tempfile
import unittest
from pathlib import Path

from postturn_audit.doctor import format_doctor
from postturn_audit.store import AuditStore


class DoctorTests(unittest.TestCase):
    def test_format_doctor_marks_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(Path(tmp) / "audit.db")
            try:
                result = {
                    "ready": False,
                    "db": {"path": str(store.path), "stats": store.stats()},
                    "gateway": {"url": "http://127.0.0.1:18080", "health": False, "model_present": False, "model": "chat-gemma4"},
                    "atspi": {"app_filter": "ChatGPT", "ready": False, "apps_matched": 1, "text_nodes": 0, "hint": "reabra"},
                    "tools": {"notify-send": True, "clipboard": False, "gtk4": True},
                }
                text = format_doctor(result)
                self.assertIn("pendências", text)
                self.assertIn("reabra", text)
                self.assertIn("[!] gateway", text)
            finally:
                store.close()

    def test_format_doctor_ready(self):
        result = {
            "ready": True,
            "db": {"path": "/tmp/x", "stats": {"turns": 1, "audits": 1}},
            "gateway": {"url": "http://127.0.0.1:18080", "health": True, "model_present": True, "model": "chat-gemma4"},
            "atspi": {"app_filter": "ChatGPT", "ready": True, "apps_matched": 1, "text_nodes": 10},
            "tools": {"notify-send": True, "clipboard": True, "gtk4": True},
        }
        self.assertIn("pronto", format_doctor(result))


if __name__ == "__main__":
    unittest.main()
