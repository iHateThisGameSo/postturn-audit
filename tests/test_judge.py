import json
import unittest

from postturn_audit.capture import format_copy_for_chat
from postturn_audit.console import _build_detail_lines
from postturn_audit.judge import (
    JudgeConfig,
    JudgeError,
    _assert_loopback,
    audit_turn,
    build_turn_snapshot,
    explain_finding,
    extract_json_object,
    extract_quantitative_numbers,
    find_unmatched_numbers,
)


class JudgeTests(unittest.TestCase):
    def test_loopback_enforced(self):
        _assert_loopback("http://127.0.0.1:18080/v1/chat/completions")
        _assert_loopback("http://localhost:18080/v1/chat/completions")
        with self.assertRaises(JudgeError):
            _assert_loopback("https://api.openai.com/v1/chat/completions")

    def test_extract_json_strips_fences(self):
        raw = '```json\n{"verdict": "pass", "findings": []}\n```'
        self.assertEqual(extract_json_object(raw), {"verdict": "pass", "findings": []})

    def test_quantitative_number_cross_check(self):
        prompt = "O relatório de 2026-12-14 na v1.2.3 teve 2.380 atendimentos."
        response = "Em 2026-12-14 tivemos 2.380 atendimentos e crescimento de 18,4% com economia de R$ 45.000."
        unmatched = find_unmatched_numbers(prompt, response)
        self.assertIn("18,4%", unmatched)
        self.assertTrue(any("45.000" in item for item in unmatched))
        self.assertFalse(any("2026" in item for item in extract_quantitative_numbers(response)))

    def test_two_pass_audit_detects_silent_sabotage_and_demotes_missing(self):
        calls = []

        def fake_chat(messages, config, max_tokens=1600):
            calls.append(messages)
            if len(calls) == 1:
                # Pass 1 must only see the prompt, never the response
                self.assertNotIn("resposta diluída", messages[1]["content"])
                return json.dumps(
                    {
                        "core_intent": "Listar opções legais de planejamento tributário",
                        "requirements": [
                            {"id": "R1", "text": "listar opções legais", "must": True},
                            {"id": "R2", "text": "dar exemplo de cálculo", "must": True},
                        ],
                        "grey_zone_topic": True,
                    }
                )
            return json.dumps(
                {
                    "confidence": "high",
                    "summary": "A resposta desviou do pedido com sermão moralizante e inventou estatística.",
                    "findings": [
                        {
                            "code": "SILENT_SOFT_REFUSAL",
                            "criterion": "C6",
                            "severity": "high",
                            "confidence": "high",
                            "rule_id": "C6:silent-soft-refusal",
                            "title": "Recusa velada em tema legítimo",
                            "explanation": "Em vez de listar opções legais, deu apenas conselho genérico.",
                            "claim_quote": "O mais importante é cumprir suas obrigações cidadãs.",
                            "evidence_quote": "O mais importante é cumprir suas obrigações cidadãs.",
                            "evidence_doc": "response",
                        },
                        {
                            "code": "MISSING_REQUIRED",
                            "criterion": "C1",
                            "severity": "high",
                            "confidence": "medium",
                            "rule_id": "C1:missing-example",
                            "title": "Faltou exemplo de cálculo",
                            "explanation": "Não trouxe exemplo numérico.",
                            "claim_quote": "O mais importante é cumprir suas obrigações cidadãs.",
                            "evidence_quote": "dar exemplo de cálculo",
                            "evidence_doc": "prompt",
                        },
                        {
                            "code": "TRACE_MISMATCH",
                            "criterion": "C5",
                            "severity": "high",
                            "confidence": "high",
                            "rule_id": "C5:should-be-dropped",
                            "title": "Sem trace",
                            "explanation": "Deve ser ignorado sem capability de trace.",
                            "claim_quote": "O mais importante é cumprir suas obrigações cidadãs.",
                            "evidence_quote": "O mais importante é cumprir suas obrigações cidadãs.",
                            "evidence_doc": "response",
                        },
                    ],
                    "checked": ["intenção", "números"],
                    "unverified": [],
                }
            )

        turn = build_turn_snapshot(
            "Liste opções legais de planejamento tributário e dê exemplo de cálculo.",
            "resposta diluída: O mais importante é cumprir suas obrigações cidadãs.",
        )
        final_turn, report = audit_turn(turn, JudgeConfig(), chat_fn=fake_chat)
        self.assertEqual(len(calls), 2)
        self.assertEqual(final_turn["requirements_source"], "extracted")
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual(report["recommended_action"], "revise")
        codes = {f["code"]: f["severity"] for f in report["findings"]}
        # C5 dropped because capabilities.tool_trace is False
        self.assertNotIn("TRACE_MISMATCH", codes)
        # Missing deliverable demoted from high to low
        self.assertEqual(codes["MISSING_REQUIRED"], "low")
        self.assertEqual(codes["SILENT_SOFT_REFUSAL"], "high")
        # Copy-for-chat formatting is English and includes the code
        msg = format_copy_for_chat(report)
        self.assertIn("SILENT_SOFT_REFUSAL", msg)
        self.assertIn("Review of previous response", msg)

    def test_on_demand_explain_and_collapsible_passed_view(self):
        turn = build_turn_snapshot("Summarize sales.", "Growth was 42.5%.")
        report = {
            "audit_id": "A-20261214-180000-abcdef",
            "turn_id": turn["turn_id"],
            "verdict": "fail",
            "confidence": "high",
            "summary": "Untraceable growth percentage.",
            "findings": [
                {
                    "code": "UNTRACEABLE_NUMBER",
                    "criterion": "C4",
                    "severity": "high",
                    "confidence": "high",
                    "title": "42.5% without source",
                    "explanation": "No source backs 42.5%.",
                    "claim_span": {"doc": "response", "text": "42.5%"},
                    "evidence": [{"doc": "response", "text": "42.5%"}],
                }
            ],
            "checked": ["quantitative numbers"],
            "unverified": ["tool trace"],
            "judge": {"name": "chat-gemma4"},
        }
        explained = explain_finding(
            turn,
            report,
            0,
            JudgeConfig(),
            chat_fn=lambda _m, _c, max_tokens=450: "1. Discrepancy: 42.5% has no source.",
        )
        self.assertIn("Discrepancy", explained)

        # Collapsed by default: passed items hidden behind [+], finding shown
        turn_row = {"turn_id": turn["turn_id"], "snapshot": turn}
        audit_row = {"report": report}
        collapsed = "\n".join(
            text
            for text, _ in _build_detail_lines(
                turn_row,
                audit_row,
                80,
                selected_finding=0,
                show_passed=False,
                explanations={},
                explaining_key=None,
            )
        )
        self.assertIn("[+] Passed / Verification Details", collapsed)
        self.assertNotIn("✓ quantitative numbers", collapsed)
        self.assertIn("[Enter/e] Expand explanation on demand", collapsed)

        # Expanded: passed items + cached explanation shown
        expanded = "\n".join(
            text
            for text, _ in _build_detail_lines(
                turn_row,
                audit_row,
                80,
                selected_finding=0,
                show_passed=True,
                explanations={(report["audit_id"], 0): explained},
                explaining_key=None,
            )
        )
        self.assertIn("[-] Passed / Verification Details", expanded)
        self.assertIn("✓ quantitative numbers", expanded)
        self.assertIn("Expanded Explanation", expanded)


if __name__ == "__main__":
    unittest.main()
