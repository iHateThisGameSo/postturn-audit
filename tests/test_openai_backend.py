import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from postturn_audit.daemon import get_backend, set_backend, toggle_backend
from postturn_audit.judge import JudgeConfig, JudgeError
from postturn_audit.openai_backend import call_openai_responses, extract_responses_text


class OpenAIBackendTests(unittest.TestCase):
    def test_extract_responses_text_direct_and_nested(self):
        self.assertEqual(extract_responses_text({"output_text": "hello"}), "hello")
        nested = {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": '{"verdict": "pass"}'}]}
            ]
        }
        self.assertEqual(extract_responses_text(nested), '{"verdict": "pass"}')

    def test_missing_eval_key_is_rejected_without_network(self):
        with mock.patch.dict(
            os.environ,
            {"OPENAI_API_KEY_EVAL": "", "POSTTURN_OPENAI_NO_COFRE": "1"},
            clear=False,
        ):
            with self.assertRaises(JudgeError) as ctx:
                call_openai_responses([{"role": "user", "content": "hi"}], JudgeConfig())
            self.assertIn("OPENAI_API_KEY_EVAL", str(ctx.exception))

    def test_backend_toggle_persists_in_control_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            self.assertEqual(get_backend(state_dir), "local")
            toggle_backend(state_dir)
            self.assertEqual(get_backend(state_dir), "api")
            toggle_backend(state_dir)
            self.assertEqual(get_backend(state_dir), "local")
            set_backend("api", state_dir)
            self.assertEqual(get_backend(state_dir), "api")
            with self.assertRaises(ValueError):
                set_backend("invalid", state_dir)


if __name__ == "__main__":
    unittest.main()
