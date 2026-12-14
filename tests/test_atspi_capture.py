import io
import unittest
from unittest.mock import patch

from postturn_audit.atspi_capture import _app_matches, _node_text, _safe, dump_tree, list_apps


class FakeNode:
    def __init__(self, text="", fail=False):
        self.text = text
        self.fail = fail

    def get_character_count(self):
        if self.fail:
            raise RuntimeError("no text interface")
        return len(self.text)

    def get_text(self, start, end):
        return self.text[start:end]


class TreeNode:
    def __init__(self, name="", role="unknown", text="", children=None, pid=100):
        self.name = name
        self.role = role
        self.text = text
        self.children = list(children or [])
        self.pid = pid

    def get_name(self):
        return self.name

    def get_role_name(self):
        return self.role

    def get_description(self):
        return ""

    def get_character_count(self):
        return len(self.text)

    def get_text(self, start, end):
        return self.text[start:end]

    def get_interfaces(self):
        return []

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index] if 0 <= index < len(self.children) else None

    def get_process_id(self):
        return self.pid


class FakeDesktop:
    def __init__(self, children):
        self.children = children

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index] if 0 <= index < len(self.children) else None


class FakeAtspi:
    def __init__(self, desktop):
        self.desktop = desktop

    def get_desktop(self, _index):
        return self.desktop


class AtspiCaptureTests(unittest.TestCase):
    def test_node_text(self):
        self.assertEqual(_node_text(FakeNode("hello")), "hello")

    def test_node_text_without_text_interface(self):
        self.assertIsNone(_node_text(FakeNode(fail=True)))

    def test_safe_fallback(self):
        self.assertEqual(_safe(lambda: 1 / 0, "fallback"), "fallback")

    def test_app_matches_frame_title(self):
        app = TreeNode("Codex", "application", children=[TreeNode("ChatGPT", "frame")])
        self.assertTrue(_app_matches(app, "ChatGPT"))
        self.assertTrue(_app_matches(app, "codex"))
        self.assertFalse(_app_matches(app, "Firefox"))

    def test_dump_tree_finds_app_by_frame_title(self):
        frame = TreeNode("ChatGPT", "frame", children=[TreeNode("texto", "paragraph", text="olá")])
        app = TreeNode("Codex", "application", children=[frame])
        atspi = FakeAtspi(FakeDesktop([app]))
        out = io.StringIO()
        with patch("postturn_audit.atspi_capture._load_atspi", return_value=atspi):
            summary = dump_tree("ChatGPT", out)
        self.assertEqual(summary["apps"], 1)
        self.assertEqual(summary["matched_app_names"], ["Codex"])
        self.assertIn('"role": "paragraph"', out.getvalue())

    def test_list_apps_exposes_frame_titles(self):
        app = TreeNode("Codex", "application", children=[TreeNode("ChatGPT", "frame")])
        atspi = FakeAtspi(FakeDesktop([app]))
        with patch("postturn_audit.atspi_capture._load_atspi", return_value=atspi):
            apps = list_apps()
        self.assertEqual(apps[0]["child_names"], ["ChatGPT"])


if __name__ == "__main__":
    unittest.main()
