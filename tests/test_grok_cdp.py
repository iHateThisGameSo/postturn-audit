import unittest

from postturn_audit.grok_cdp import _assert_loopback, parse_cdp_snapshot


class GrokCdpTests(unittest.TestCase):
    def test_loopback_enforced(self):
        _assert_loopback("http://127.0.0.1:9229")
        _assert_loopback("ws://localhost:9229/devtools/page/1")
        with self.assertRaises(RuntimeError):
            _assert_loopback("http://192.168.1.50:9229")

    def test_parse_cdp_snapshot_and_streaming_deferral(self):
        snap = {
            "title": "Veepy · Glenn Ops",
            "streaming": False,
            "messages": [
                {"header": "You", "text": "Check Glenn disk usage."},
                {"header": "Grok Veepy", "text": "Root partition is at 42% usage."},
            ],
        }
        turns = parse_cdp_snapshot(snap)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].app_name, "GrokBot")
        self.assertEqual(turns[0].provider, "xAI")
        self.assertEqual(turns[0].prompt, "Check Glenn disk usage.")
        self.assertEqual(turns[0].response, "Root partition is at 42% usage.")

        snap["streaming"] = True
        self.assertEqual(parse_cdp_snapshot(snap), [])


if __name__ == "__main__":
    unittest.main()
