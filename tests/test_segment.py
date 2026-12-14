import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from postturn_audit import segment

FIXTURE = Path(__file__).parent / "fixtures" / "atspi_electron_example.jsonl"


def record(
    path,
    depth,
    role,
    *,
    name="",
    text=None,
    child_count=0,
    app="Codex",
    pid=1,
    description="",
):
    return {
        "app": app,
        "pid": pid,
        "depth": depth,
        "path": path,
        "role": role,
        "name": name,
        "description": description,
        "text": text,
        "interfaces": ["Accessible", "Text"],
        "child_count": child_count,
    }


def labeled_turn_tree(user_label="You said:", assistant_label="ChatGPT said:"):
    root = "/app[3]"
    return [
        record(root, 0, "application", name="Codex", child_count=1),
        record(f"{root}/0", 1, "frame", name="ChatGPT", child_count=1),
        record(f"{root}/0/0", 2, "list", name="Chat history", child_count=2),
        record(f"{root}/0/0/0", 3, "list item", child_count=1),
        record(f"{root}/0/0/0/0", 4, "group", child_count=2),
        record(f"{root}/0/0/0/0/0", 5, "heading", name=user_label, text=user_label),
        record(
            f"{root}/0/0/0/0/1",
            5,
            "paragraph",
            text="Pergunta curta.",
            child_count=1,
        ),
        record(
            f"{root}/0/0/0/0/1/0",
            6,
            "static text",
            name="Pergunta curta.",
            text="Pergunta curta.",
        ),
        record(f"{root}/0/0/1", 3, "list item", child_count=2),
        record(f"{root}/0/0/1/0", 4, "group", child_count=2),
        record(f"{root}/0/0/1/0/0", 5, "heading", name=assistant_label, text=assistant_label),
        record(
            f"{root}/0/0/1/0/1",
            5,
            "paragraph",
            text="Resposta curta.",
            child_count=1,
        ),
        record(
            f"{root}/0/0/1/0/1/0",
            6,
            "static text",
            name="Resposta curta.",
            text="Resposta curta.",
        ),
        record(f"{root}/0/0/1/1", 4, "tool bar", name="Actions", child_count=1),
        record(f"{root}/0/0/1/1/0", 5, "push button", name="Copy"),
    ]


class SegmentTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.counter = 0

    def dump(self, records):
        self.counter += 1
        path = Path(self.tmp.name) / f"dump-{self.counter}.jsonl"
        path.write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
            encoding="utf-8",
        )
        return path

    def test_fixture_two_labeled_turns(self):
        parsed = segment.load_dump(FIXTURE)
        messages = segment.segment_messages(parsed.roots)
        self.assertEqual(len(messages), 4)
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual(messages[0]["text"], "Explique em duas frases por que o céu é azul.")
        self.assertIn("A luz do Sol", messages[1]["text"])
        self.assertEqual(messages[2]["text"], "E por que o pôr do sol fica vermelho?")
        self.assertTrue(all(m["confidence"] == "high" for m in messages))
        self.assertFalse(segment.detect_streaming(parsed.roots))
        latest = segment.latest_complete_turn(messages)
        self.assertEqual(latest["turn_index"], 2)
        self.assertEqual(latest["prompt"], "E por que o pôr do sol fica vermelho?")
        self.assertIn("laranja e vermelho", latest["response"])

    def test_fixture_ui_nodes_are_not_message_text(self):
        report = segment.segment_dump(FIXTURE)
        combined = "\n".join(message["text"] for message in report["messages"])
        for ui_text in ("Copy", "Edit", "Regenerate", "Send", "Response actions"):
            self.assertNotIn(ui_text, combined)

    def test_portuguese_labels(self):
        path = self.dump(labeled_turn_tree("Você disse:", "O ChatGPT disse:"))
        report = segment.segment_dump(path)
        self.assertEqual([m["role"] for m in report["messages"]], ["user", "assistant"])
        self.assertEqual(report["latest_turn"]["prompt"], "Pergunta curta.")
        self.assertEqual(report["latest_turn"]["response"], "Resposta curta.")
        self.assertFalse(report["warnings"])

    def test_inline_label_body(self):
        root = "/app[5]"
        records = [
            record(root, 0, "application", name="Codex", child_count=1),
            record(f"{root}/0", 1, "frame", name="ChatGPT", child_count=1),
            record(f"{root}/0/0", 2, "list item", child_count=2),
            record(
                f"{root}/0/0/0",
                3,
                "heading",
                name="You said: pergunta inline",
                text="You said: pergunta inline",
                child_count=1,
            ),
            record(
                f"{root}/0/0/0/0",
                4,
                "static text",
                name="pergunta inline",
                text="pergunta inline",
            ),
            record(
                f"{root}/0/0/1",
                3,
                "heading",
                name="ChatGPT said: resposta inline",
                text="ChatGPT said: resposta inline",
            ),
        ]
        report = segment.segment_dump(self.dump(records))
        self.assertEqual(report["messages"][0]["role"], "user")
        self.assertEqual(report["messages"][0]["text"], "pergunta inline")
        self.assertEqual(report["messages"][1]["role"], "assistant")
        self.assertEqual(report["messages"][1]["text"], "resposta inline")

    def test_article_fallback_with_role_hints(self):
        root = "/app[7]"
        records = [
            record(root, 0, "application", name="Codex", child_count=1),
            record(f"{root}/0", 1, "frame", name="ChatGPT", child_count=1),
            record(f"{root}/0/0", 2, "document web", name="ChatGPT", child_count=2),
            record(f"{root}/0/0/0", 3, "article", name="Message from user", child_count=1),
            record(
                f"{root}/0/0/0/0",
                4,
                "paragraph",
                text="Qual é a capital do Brasil?",
                child_count=1,
            ),
            record(
                f"{root}/0/0/0/0/0",
                5,
                "static text",
                text="Qual é a capital do Brasil?",
            ),
            record(f"{root}/0/0/1", 3, "article", name="ChatGPT response", child_count=2),
            record(f"{root}/0/0/1/0", 4, "paragraph", text="Brasília.", child_count=1),
            record(f"{root}/0/0/1/0/0", 5, "static text", text="Brasília."),
            record(f"{root}/0/0/1/1", 4, "tool bar", name="Actions", child_count=1),
            record(f"{root}/0/0/1/1/0", 5, "push button", name="Regenerate"),
        ]
        report = segment.segment_dump(self.dump(records))
        self.assertEqual([m["role"] for m in report["messages"]], ["user", "assistant"])
        self.assertEqual(report["messages"][0]["text"], "Qual é a capital do Brasil?")
        self.assertEqual(report["messages"][1]["text"], "Brasília.")
        self.assertEqual(report["messages"][1]["confidence"], "medium")
        self.assertTrue(all("Regenerate" not in m["text"] for m in report["messages"]))
        self.assertEqual(report["latest_turn"]["response"], "Brasília.")

    def test_article_fallback_without_hints_stays_unknown(self):
        root = "/app[8]"
        records = [
            record(root, 0, "application", name="Codex", child_count=1),
            record(f"{root}/0", 1, "frame", name="ChatGPT", child_count=1),
            record(f"{root}/0/0", 2, "document web", name="ChatGPT", child_count=2),
            record(f"{root}/0/0/0", 3, "article", child_count=1),
            record(f"{root}/0/0/0/0", 4, "paragraph", text="Primeiro bloco.", child_count=0),
            record(f"{root}/0/0/1", 3, "article", child_count=1),
            record(f"{root}/0/0/1/0", 4, "paragraph", text="Segundo bloco.", child_count=0),
        ]
        report = segment.segment_dump(self.dump(records))
        self.assertEqual([m["role"] for m in report["messages"]], ["unknown", "unknown"])
        self.assertEqual([m["confidence"] for m in report["messages"]], ["low", "low"])
        self.assertIsNone(report["latest_turn"])
        self.assertTrue(any("role is unknown" in warning for warning in report["warnings"]))

    def test_streaming_detected_and_latest_turn_is_none(self):
        records = labeled_turn_tree()
        records[12] = record(
            records[12]["path"],
            records[12]["depth"],
            "paragraph",
            text="Resposta parcial",
            child_count=1,
        )
        records[13] = record(
            records[13]["path"],
            records[13]["depth"],
            "static text",
            name="Resposta parcial",
            text="Resposta parcial",
        )
        records.append(
            record(
                "/app[3]/0/1",
                2,
                "tool bar",
                name="Response actions",
                child_count=1,
            )
        )
        records.append(
            record("/app[3]/0/1/0", 3, "push button", name="Stop generating")
        )
        report = segment.segment_dump(self.dump(records))
        self.assertTrue(report["streaming"])
        self.assertEqual(len(report["messages"]), 2)
        self.assertIsNone(report["latest_turn"])

    def test_streaming_detection_accepts_flat_nodes_and_portuguese(self):
        self.assertTrue(
            segment.detect_streaming(
                [record("/app[1]", 0, "push button", name="Parar de gerar")]
            )
        )
        self.assertFalse(
            segment.detect_streaming([record("/app[1]", 0, "push button", name="Send")])
        )
        self.assertTrue(
            segment.detect_streaming(
                [record("/app[1]", 0, "status bar", text="Stop generating")]
            )
        )
        self.assertTrue(
            segment.detect_streaming(
                [record("/app[1]", 0, "static text", text="Parar de gerar")]
            )
        )

    def test_parent_child_and_sibling_duplicates_are_removed(self):
        root = "/app[9]"
        records = [
            record(root, 0, "application", name="Codex", child_count=1),
            record(f"{root}/0", 1, "list item", child_count=2),
            record(f"{root}/0/0", 2, "heading", name="You said:", text="You said:"),
            record(f"{root}/0/1", 2, "paragraph", text="A\nB", child_count=3),
            record(f"{root}/0/1/0", 3, "static text", text="A"),
            record(f"{root}/0/1/1", 3, "static text", text="B"),
            record(f"{root}/0/1/2", 3, "static text", text="B"),
        ]
        report = segment.segment_dump(self.dump(records))
        self.assertEqual(report["messages"][0]["text"], "A\nB")

    def test_parsing_out_of_order_lines(self):
        lines = FIXTURE.read_text(encoding="utf-8").splitlines()
        path = Path(self.tmp.name) / "reversed.jsonl"
        path.write_text("\n".join(reversed(lines)) + "\n", encoding="utf-8")
        report = segment.segment_dump(path)
        self.assertEqual(report["stats"]["nodes"], len(lines))
        self.assertEqual(report["stats"]["roots"], 1)
        self.assertEqual(len(report["messages"]), 4)
        self.assertEqual(report["latest_turn"]["turn_index"], 2)
        self.assertFalse(any("missing parent" in warning for warning in report["warnings"]))

    def test_truncated_jsonl_and_child_counts_warn(self):
        lines = FIXTURE.read_text(encoding="utf-8").splitlines()[:12]
        path = Path(self.tmp.name) / "truncated.jsonl"
        path.write_text(
            "\n".join(lines)
            + '\n{"app": "Codex", "pid": 8909, "path": "/app[14]/0/0/0/0/1/0/2"',
            encoding="utf-8",
        )
        parsed = segment.load_dump(path)
        self.assertTrue(parsed.stats["truncated"])
        self.assertEqual(parsed.stats["invalid_lines"], 1)
        self.assertTrue(any("invalid JSON" in warning for warning in parsed.warnings))
        self.assertTrue(
            any(
                "declares" in warning and "possible truncation" in warning
                for warning in parsed.warnings
            )
        )
        report = segment.segment_dump(path)
        self.assertEqual(report["messages"][0]["role"], "user")

    def test_missing_parent_is_kept_as_orphan_with_warning(self):
        path = self.dump(
            [
                record("/app[2]/0/7", 2, "paragraph", text="Órfão", child_count=0),
                record("/app[2]", 0, "application", name="Codex", child_count=0),
            ]
        )
        parsed = segment.load_dump(path)
        self.assertEqual(len(parsed.roots), 2)
        self.assertTrue(any("missing parent" in warning for warning in parsed.warnings))
        self.assertEqual(parsed.stats["missing_parents"], 1)

    def test_depth_mismatch_warns_but_keeps_path(self):
        path = self.dump(
            [
                record("/app[2]", 0, "application", name="Codex", child_count=1),
                record("/app[2]/0", 9, "frame", name="ChatGPT", child_count=0),
            ]
        )
        parsed = segment.load_dump(path)
        self.assertEqual(parsed.stats["depth_mismatches"], 1)
        self.assertTrue(any("disagrees with path depth" in warning for warning in parsed.warnings))

    def test_nested_mapping_tree_is_accepted(self):
        tree = {
            "role": "list item",
            "children": [
                {"role": "heading", "name": "You said:", "text": "You said:"},
                {"role": "paragraph", "text": "Pergunta."},
                {
                    "role": "group",
                    "children": [
                        {"role": "heading", "name": "ChatGPT said:", "text": "ChatGPT said:"},
                        {"role": "paragraph", "text": "Resposta."},
                    ],
                },
            ],
        }
        messages = segment.segment_messages(tree)
        self.assertEqual([message["role"] for message in messages], ["user", "assistant"])
        self.assertEqual(messages[1]["text"], "Resposta.")

    def test_latest_turn_joins_consecutive_assistant_blocks(self):
        messages = [
            {"role": "user", "text": "P"},
            {"role": "assistant", "text": "A1"},
            {"role": "assistant", "text": "A2"},
        ]
        latest = segment.latest_complete_turn(messages)
        self.assertEqual(latest, {"prompt": "P", "response": "A1\nA2", "turn_index": 0})

    def test_latest_turn_unknown_block_breaks_pair(self):
        messages = [
            {"role": "user", "text": "P"},
            {"role": "unknown", "text": "talvez"},
            {"role": "assistant", "text": "A"},
        ]
        self.assertIsNone(segment.latest_complete_turn(messages))

    def test_cli_exit_codes_and_json(self):
        output = StringIO()
        self.assertEqual(segment.main(["--file", str(FIXTURE), "--json"], stdout=output), 0)
        parsed = json.loads(output.getvalue())
        self.assertEqual(parsed["latest_turn"]["turn_index"], 2)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(segment.main(["--file", str(FIXTURE)]), 0)
            self.assertEqual(
                segment.main(["--file", str(FIXTURE).replace(".jsonl", "-missing.jsonl")]),
                1,
            )
        streaming = self.dump(
            [
                record("/app[1]", 0, "application", name="Codex", child_count=1),
                record("/app[1]/0", 1, "push button", name="Stop generating"),
            ]
        )
        with redirect_stdout(StringIO()):
            self.assertEqual(segment.main(["--file", str(streaming)]), 2)


if __name__ == "__main__":
    unittest.main()
