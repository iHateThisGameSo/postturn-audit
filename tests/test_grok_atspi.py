import unittest

from postturn_audit.grok_atspi import parse_grok_atspi_records


class GrokAtspiTests(unittest.TestCase):
    def test_extracts_nested_article_turns(self):
        records = [
            {"role": "article", "depth": 16, "path": "/app/1/0", "name": "You · 10:30"},
            {"role": "article", "depth": 19, "path": "/app/1/0/0/0", "name": "Summarize the server status."},
            {"role": "article", "depth": 16, "path": "/app/1/1", "name": "Grok Veepy · 10:31"},
            {"role": "article", "depth": 19, "path": "/app/1/1/0/0", "name": "Glenn is healthy with 0 failed units."},
        ]
        turns = parse_grok_atspi_records(records)
        self.assertEqual(len(turns), 1)
        t = turns[0]
        self.assertEqual(t.app_name, "GrokBot")
        self.assertEqual(t.provider, "xAI")
        self.assertEqual(t.capture_method, "atspi")
        self.assertEqual(t.prompt, "Summarize the server status.")
        self.assertEqual(t.response, "Glenn is healthy with 0 failed units.")

    def test_defers_while_streaming(self):
        records = [
            {"role": "article", "depth": 16, "path": "/app/1/0", "name": "You"},
            {"role": "article", "depth": 19, "path": "/app/1/0/0", "name": "Hello"},
            {"role": "article", "depth": 16, "path": "/app/1/1", "name": "Grok"},
            {"role": "article", "depth": 19, "path": "/app/1/1/0", "name": "Typing..."},
            {"role": "push button", "depth": 12, "path": "/app/2", "name": "Stop generating"},
        ]
        self.assertEqual(parse_grok_atspi_records(records), [])


if __name__ == "__main__":
    unittest.main()
