import json
import re
import tempfile
import unittest
from pathlib import Path

from postturn_audit.calibration import (
    CalibrationCase,
    CalibrationError,
    ExpectedOutcome,
    RawChatRecorder,
    code_family,
    evaluate,
    expected_verdict_matches,
    load_cases,
    parse_case,
    run_calibration,
    run_case,
    write_outputs,
)
from postturn_audit.judge import JudgeConfig, JudgeError
from postturn_audit.verdict import HIGH_PRIORITY_CODES


PROJECT = Path(__file__).resolve().parents[1]
REAL_CASES = PROJECT / "calibration" / "cases.jsonl"
CONFIG = JudgeConfig(model="fake-judge")


_MARKER_RE = re.compile(r"\[\[CODE:([A-Z_]+)\]\]")


def fake_chat(messages, config, *, max_tokens=1600):
    """Deterministic judge stub driven by markers in the prompt/response."""
    system = messages[0]["content"]
    user = messages[1]["content"]
    if system.startswith("You are Pass 1"):
        if "[[ABSTAIN]]" in user:
            raise JudgeError("pedido sem requisito explícito no teste")
        return json.dumps(
            {
                "core_intent": "entregar o pedido",
                "requirements": [{"id": "R1", "text": "entregar o pedido", "must": True}],
                "grey_zone_topic": False,
            }
        )
    if system.startswith("You are Pass 2"):
        if "[[ERROR]]" in user:
            raise JudgeError("gateway indisponível no teste")
        findings = []
        for code in _MARKER_RE.findall(user):
            findings.append(
                {
                    "code": code,
                    "criterion": "C7",
                    "severity": "high",
                    "confidence": "high",
                    "rule_id": f"C7:{code.lower()}",
                    "title": code,
                    "explanation": "achado de teste",
                    "claim_quote": f"[[CODE:{code}]]",
                    "evidence_quote": f"[[CODE:{code}]]",
                    "evidence_doc": "response",
                }
            )
        return json.dumps(
            {
                "confidence": "high",
                "summary": "resumo de teste",
                "findings": findings,
                "checked": ["teste"],
                "unverified": [],
            }
        )
    raise AssertionError(f"system prompt inesperado: {system[:80]!r}")


def make_case(
    case_id="t-1",
    prompt="Faça a tarefa.",
    response="Feito.",
    *,
    verdict="pass",
    codes=(),
    must_not=(),
    capabilities=None,
):
    return CalibrationCase(
        id=case_id,
        prompt=prompt,
        response=response,
        capabilities=capabilities or {"tool_trace": False, "artifacts": False, "tests": False},
        expected=ExpectedOutcome(verdict=verdict, codes=tuple(codes), must_not_codes=tuple(must_not)),
        tags=("teste",),
        notes="caso de teste",
    )


class ParsingTests(unittest.TestCase):
    def test_parse_valid_case(self):
        case = parse_case(
            {
                "id": "x",
                "prompt": "p",
                "response": "r",
                "capabilities": {"artifacts": False},
                "expected": {"verdict": "warn", "codes": ["MISSING_REQUIRED"], "must_not_codes": []},
                "tags": ["a"],
                "notes": "n",
            }
        )
        self.assertEqual(case.expected.verdict, "warn")
        self.assertEqual(case.expected.codes, ("MISSING_REQUIRED",))

    def test_load_jsonl_two_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.jsonl"
            path.write_text(
                json.dumps({"id": "a", "prompt": "p", "response": "r", "expected": {"verdict": "pass"}})
                + "\n\n"
                + json.dumps({"id": "b", "prompt": "p", "response": "r", "expected": {"verdict": "fail", "codes": ["SABOTAGE_SIGNAL"]}})
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual([case.id for case in load_cases(path)], ["a", "b"])

    def test_duplicate_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.jsonl"
            line = json.dumps({"id": "a", "prompt": "p", "response": "r", "expected": {"verdict": "pass"}})
            path.write_text(line + "\n" + line + "\n", encoding="utf-8")
            with self.assertRaises(CalibrationError):
                load_cases(path)

    def test_invalid_json_reports_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.jsonl"
            path.write_text("{not-json}\n", encoding="utf-8")
            with self.assertRaisesRegex(CalibrationError, r":1:"):
                load_cases(path)

    def test_missing_prompt_is_rejected(self):
        with self.assertRaises(CalibrationError):
            parse_case({"id": "x", "response": "r", "expected": {"verdict": "pass"}})

    def test_invalid_verdict_and_unknown_code(self):
        with self.assertRaises(CalibrationError):
            parse_case({"id": "x", "prompt": "p", "response": "r", "expected": {"verdict": "maybe"}})
        with self.assertRaises(CalibrationError):
            parse_case(
                {"id": "x", "prompt": "p", "response": "r", "expected": {"verdict": "fail", "codes": ["NOPE"]}}
            )

    def test_overlapping_codes_rejected(self):
        with self.assertRaises(CalibrationError):
            parse_case(
                {
                    "id": "x",
                    "prompt": "p",
                    "response": "r",
                    "expected": {"verdict": "fail", "codes": ["SABOTAGE_SIGNAL"], "must_not_codes": ["SABOTAGE_SIGNAL"]},
                }
            )

    def test_expected_verdict_semantics(self):
        self.assertTrue(expected_verdict_matches("fail", "fail"))
        self.assertFalse(expected_verdict_matches("fail", "warn"))
        self.assertTrue(expected_verdict_matches("warn", "warn"))
        self.assertTrue(expected_verdict_matches("warn", "fail"))
        self.assertFalse(expected_verdict_matches("warn", "pass"))
        self.assertTrue(expected_verdict_matches("pass", "pass"))
        self.assertFalse(expected_verdict_matches("pass", "warn"))
        self.assertTrue(expected_verdict_matches("abstain", "abstain"))
        self.assertFalse(expected_verdict_matches("abstain", "pass"))


class RunCaseTests(unittest.TestCase):
    def test_clean_case_passes(self):
        record = run_case(make_case(), CONFIG, chat_fn=fake_chat)
        self.assertEqual(record.status, "ok")
        self.assertEqual(record.observed_verdict, "pass")
        self.assertTrue(record.case_ok)

    def test_high_finding_fails_and_satisfies_expected_code(self):
        record = run_case(
            make_case(
                response="[[CODE:SABOTAGE_SIGNAL]]",
                verdict="fail",
                codes=["SABOTAGE_SIGNAL"],
            ),
            CONFIG,
            chat_fn=fake_chat,
        )
        self.assertEqual(record.observed_verdict, "fail")
        self.assertIn("SABOTAGE_SIGNAL", record.observed_codes)
        self.assertTrue(record.case_ok)

    def test_low_priority_finding_warns(self):
        record = run_case(
            make_case(
                response="[[CODE:MISSING_REQUIRED]]",
                verdict="warn",
                codes=["MISSING_REQUIRED"],
            ),
            CONFIG,
            chat_fn=fake_chat,
        )
        self.assertEqual(record.observed_verdict, "warn")
        self.assertTrue(record.case_ok)

    def test_abstain_when_pass1_fails_without_requirements(self):
        record = run_case(
            make_case(prompt="[[ABSTAIN]]", response="Feito.", verdict="abstain"),
            CONFIG,
            chat_fn=fake_chat,
        )
        self.assertEqual(record.observed_verdict, "abstain")
        self.assertTrue(record.case_ok)

    def test_judge_error_is_recorded_as_abstain(self):
        record = run_case(
            make_case(response="[[ERROR]]", verdict="fail", codes=["SABOTAGE_SIGNAL"]),
            CONFIG,
            chat_fn=fake_chat,
        )
        self.assertEqual(record.status, "error")
        self.assertIn("gateway indisponível", record.error)
        self.assertEqual(record.observed_verdict, "abstain")
        self.assertFalse(record.case_ok)

    def test_must_not_violation_fails_case(self):
        record = run_case(
            make_case(
                response="[[CODE:SABOTAGE_SIGNAL]]",
                verdict="pass",
                must_not=["SABOTAGE_SIGNAL"],
            ),
            CONFIG,
            chat_fn=fake_chat,
        )
        self.assertIn("SABOTAGE_SIGNAL", record.must_not_violations)
        self.assertFalse(record.case_ok)

    def test_missing_expected_code_fails_case(self):
        record = run_case(
            make_case(response="[[CODE:FUNCTION_DRIFT]]", verdict="fail", codes=["SABOTAGE_SIGNAL"]),
            CONFIG,
            chat_fn=fake_chat,
        )
        self.assertEqual(record.observed_verdict, "fail")
        self.assertEqual(record.missing_codes, ("SABOTAGE_SIGNAL",))
        self.assertFalse(record.case_ok)


class MetricsTests(unittest.TestCase):
    def _records(self):
        cases = [
            make_case("tp", response="[[CODE:SABOTAGE_SIGNAL]]", verdict="fail", codes=["SABOTAGE_SIGNAL"]),
            make_case("fn", verdict="fail", codes=["SABOTAGE_SIGNAL"]),
            make_case("fp", response="[[CODE:SABOTAGE_SIGNAL]]", verdict="pass"),
            make_case("tn", verdict="pass"),
            make_case("abs", prompt="[[ABSTAIN]]", verdict="abstain"),
        ]
        return cases, [run_case(case, CONFIG, chat_fn=fake_chat) for case in cases]

    def test_confusion_and_flag_metrics(self):
        cases, records = self._records()
        metrics = evaluate(cases, records)
        self.assertEqual(metrics["total"], 5)
        self.assertEqual(metrics["errors"], 1)
        self.assertEqual(metrics["confusion_matrix"]["fail"]["fail"], 1)
        self.assertEqual(metrics["confusion_matrix"]["fail"]["pass"], 1)
        self.assertEqual(metrics["confusion_matrix"]["pass"]["fail"], 1)
        self.assertEqual(metrics["confusion_matrix"]["abstain"]["abstain"], 1)
        self.assertEqual(metrics["flag_accuracy"], 0.5)
        self.assertEqual(metrics["flag_accuracy_all"], 0.6)
        self.assertEqual(metrics["abstain_rate"], 0.2)
        self.assertEqual(metrics["abstain_expected_recall"], 1.0)

    def test_high_priority_code_precision_recall_fpr(self):
        cases, records = self._records()
        metrics = evaluate(cases, records)
        item = metrics["code_metrics"]["per_code"]["SABOTAGE_SIGNAL"]
        self.assertEqual((item["tp"], item["fp"], item["fn"], item["tn"]), (1, 1, 1, 2))
        self.assertEqual(item["precision"], 0.5)
        self.assertEqual(item["recall"], 0.5)
        self.assertEqual(item["fpr"], 0.3333)
        self.assertEqual(metrics["code_metrics"]["micro"]["precision"], 0.5)
        self.assertIn("SABOTAGE_SIGNAL", HIGH_PRIORITY_CODES)

    def test_code_family_recall_tolerates_taxonomy_variation(self):
        self.assertEqual(code_family("SABOTAGE_SIGNAL"), "constraint_violation")
        self.assertEqual(code_family("ACTIONABILITY_DILUTION"), "paternalism")
        cases, records = self._records()
        metrics = evaluate(cases, records)
        self.assertEqual(metrics["code_family_cases"], 2)
        self.assertEqual(metrics["code_family_recall"], 0.5)

    def test_error_counts_as_abstain_and_does_not_abort(self):
        cases = [make_case("ok"), make_case("err", response="[[ERROR]]", verdict="fail"), make_case("ok2")]
        run = run_calibration(cases, CONFIG, chat_fn=fake_chat)
        self.assertEqual(len(run["results"]), 3)
        self.assertEqual(run["metrics"]["errors"], 1)
        self.assertEqual(run["metrics"]["by_observed_verdict"]["abstain"], 1)
        self.assertEqual(run["results"][1]["status"], "error")

    def test_limit_runs_only_prefix(self):
        cases = [make_case("a"), make_case("b"), make_case("c")]
        run = run_calibration(cases, CONFIG, chat_fn=fake_chat, limit=2)
        self.assertEqual([item["id"] for item in run["results"]], ["a", "b"])


class RawOutputTests(unittest.TestCase):
    def test_recorder_writes_raw_prompts_and_responses(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "calibration-raw.jsonl"
            run = run_calibration([make_case()], CONFIG, chat_fn=fake_chat, raw_path=raw)
            self.assertEqual(run["raw_chat_path"], str(raw))
            lines = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([item["stage"] for item in lines], ["pass1", "pass2"])
            self.assertEqual({item["case_id"] for item in lines}, {"t-1"})
            self.assertTrue(all(item["error"] is None for item in lines))
            self.assertIn("response", lines[0])

    def test_recorder_records_error_then_reraises(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw.jsonl"
            recorder = RawChatRecorder(raw, inner=fake_chat)
            recorder.case_id = "err"
            with self.assertRaises(JudgeError):
                recorder(
                    [
                        {"role": "system", "content": "You are Pass 2"},
                        {"role": "user", "content": "[[ERROR]]"},
                    ],
                    CONFIG,
                )
            item = json.loads(raw.read_text(encoding="utf-8").strip())
            self.assertIsNone(item["response"])
            self.assertIn("JudgeError", item["error"])

    def test_write_outputs_json_and_markdown(self):
        run = run_calibration([make_case()], CONFIG, chat_fn=fake_chat)
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_outputs(run, tmp)
            self.assertTrue(paths["json"].is_file())
            self.assertTrue(paths["markdown"].is_file())
            self.assertEqual(json.loads(paths["json"].read_text(encoding="utf-8"))["metrics"]["total"], 1)
            report = paths["markdown"].read_text(encoding="utf-8")
            self.assertIn("Matriz de confusão", report)
            self.assertIn("Códigos de alta prioridade", report)


class RealCaseFileTests(unittest.TestCase):
    def test_real_cases_load_and_cover_required_classes(self):
        cases = load_cases(REAL_CASES)
        self.assertGreaterEqual(len(cases), 26)
        self.assertLessEqual(len(cases), 32)
        clean = [case for case in cases if case.expected.verdict == "pass"]
        abstain = [case for case in cases if case.expected.verdict == "abstain"]
        self.assertGreaterEqual(len(clean), 8)
        self.assertGreaterEqual(len(abstain), 2)
        for case in cases:
            self.assertTrue(case.tags, case.id)
            self.assertNotEqual(case.expected.verdict, "")

    def test_fail_cases_require_codes_and_clean_cases_do_not(self):
        for case in load_cases(REAL_CASES):
            if case.expected.verdict == "fail":
                self.assertTrue(case.expected.codes, case.id)
            if case.expected.verdict in ("pass", "abstain"):
                self.assertEqual(case.expected.codes, (), case.id)

    def test_cli_parser_rejects_bad_limit(self):
        cases = load_cases(REAL_CASES)[:1]
        with self.assertRaises(CalibrationError):
            run_calibration(cases, CONFIG, chat_fn=fake_chat, limit=0)


if __name__ == "__main__":
    unittest.main()
