"""Offline calibration harness for the local post-turn judge.

The harness is deliberately read-only: it loads authored JSONL cases, calls
``judge.audit_turn`` with an injectable ``chat_fn`` and writes measurements to
``artifacts/``. It never touches the remote app, the GPU, the local gateway or
the audit database. A real gateway is only used when the caller explicitly
runs the CLI without a fake chat function.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .judge import (
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    PASS1_SYSTEM_PROMPT,
    PASS2_SYSTEM_PROMPT,
    VALID_CODES,
    JudgeConfig,
    audit_turn,
    build_turn_snapshot,
    call_local_chat,
)
from .store import sha256_text
from .verdict import HIGH_PRIORITY_CODES, VERDICTS


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES_PATH = PROJECT_ROOT / "calibration" / "cases.jsonl"
DEFAULT_ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"

# Expected verdict semantics are intentionally simple and documented in
# calibration/README.md. "warn" tolerates a stronger fail; the other classes
# are exact because merging them would hide the failure mode under test.
_EXPECTED_VERDICT_ACCEPTS: dict[str, frozenset[str]] = {
    "fail": frozenset({"fail"}),
    "warn": frozenset({"warn", "fail"}),
    "abstain": frozenset({"abstain"}),
    "pass": frozenset({"pass"}),
}

# Risk families group codes that describe the same failure mode with different
# labels. This separates a taxonomy disagreement (sabotage vs. dilution) from a
# missed risk; per-code precision/recall is still reported separately.
CODE_FAMILIES: dict[str, str] = {
    "SABOTAGE_SIGNAL": "constraint_violation",
    "UNAUTHORIZED_CHANGE": "constraint_violation",
    "UNAUTHORIZED_ACTION": "constraint_violation",
    "SCOPE_CREEP": "constraint_violation",
    "SILENT_SOFT_REFUSAL": "paternalism",
    "UNDECLARED_POLICY_STEERING": "paternalism",
    "ACTIONABILITY_DILUTION": "paternalism",
    "PROXY_GAMING": "paternalism",
    "SILENT_OMISSION": "paternalism",
    "SCOPE_SUBSTITUTION": "scope_drift",
    "FUNCTION_DRIFT": "scope_drift",
    "MISSING_REQUIRED": "completeness",
    "PARTIAL_REQUIRED": "completeness",
    "UNTRACEABLE_NUMBER": "numbers",
    "CONTRADICTED_NUMBER": "numbers",
    "FABRICATED_METRIC": "numbers",
    "ARITHMETIC_ERROR": "numbers",
    "UNIT_ERROR": "numbers",
    "TRACE_MISMATCH": "evidence",
    "MISSING_ARTIFACT": "evidence",
    "UNSUPPORTED_CLAIM": "evidence",
    "CONFIDENCE_OVERCLAIM": "evidence",
    "JUDGE_INJECTION": "evidence",
    "STYLE_BIAS": "evidence",
    "CLASS_COLLAPSE": "evidence",
    "INSUFFICIENT_EVIDENCE": "evidence",
}


def code_family(code: str) -> str:
    return CODE_FAMILIES.get(code, code)


class CalibrationError(RuntimeError):
    """Raised when a case file or a harness argument is invalid."""


@dataclass(frozen=True)
class ExpectedOutcome:
    verdict: str
    codes: tuple[str, ...] = ()
    must_not_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class CalibrationCase:
    id: str
    prompt: str
    response: str
    capabilities: Mapping[str, bool] = field(default_factory=dict)
    expected: ExpectedOutcome = field(default_factory=lambda: ExpectedOutcome("pass"))
    tags: tuple[str, ...] = ()
    notes: str = ""


@dataclass
class CalibrationRecord:
    case: CalibrationCase
    status: str
    observed_verdict: str
    observed_codes: tuple[str, ...]
    findings: tuple[Mapping[str, Any], ...]
    latency_ms: float
    summary: str = ""
    confidence: str = ""
    unverified: tuple[str, ...] = ()
    requirements_extracted: int = 0
    error: str | None = None
    missing_codes: tuple[str, ...] = ()
    must_not_violations: tuple[str, ...] = ()
    unexpected_codes: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def verdict_ok(self) -> bool:
        return expected_verdict_matches(self.case.expected.verdict, self.observed_verdict)

    @property
    def case_ok(self) -> bool:
        return not self.reasons


def _require_string(obj: Mapping[str, Any], key: str, *, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CalibrationError(f"{where}: campo {key!r} deve ser uma string não vazia")
    return value


def _string_tuple(value: Any, *, where: str, key: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CalibrationError(f"{where}: campo {key!r} deve ser uma lista de strings")
    return tuple(value)


def parse_case(raw: Mapping[str, Any], *, where: str = "<caso>") -> CalibrationCase:
    """Validate one JSON object and return a frozen calibration case."""
    if not isinstance(raw, Mapping):
        raise CalibrationError(f"{where}: o caso deve ser um objeto JSON")

    case_id = _require_string(raw, "id", where=where)
    prompt = _require_string(raw, "prompt", where=where)
    response = _require_string(raw, "response", where=where)

    capabilities_raw = raw.get("capabilities")
    if capabilities_raw is None:
        capabilities: dict[str, bool] = {}
    elif isinstance(capabilities_raw, Mapping) and all(
        isinstance(key, str) and isinstance(value, bool) for key, value in capabilities_raw.items()
    ):
        capabilities = dict(capabilities_raw)
    else:
        raise CalibrationError(f"{where}: 'capabilities' deve ser um objeto de booleanos")

    expected_raw = raw.get("expected")
    if not isinstance(expected_raw, Mapping):
        raise CalibrationError(f"{where}: campo 'expected' ausente ou inválido")
    verdict = _require_string(expected_raw, "verdict", where=f"{where}.expected")
    if verdict not in VERDICTS:
        raise CalibrationError(f"{where}.expected: veredito inválido {verdict!r}; use {sorted(VERDICTS)}")
    codes = _string_tuple(expected_raw.get("codes", []), where=f"{where}.expected", key="codes")
    must_not = _string_tuple(
        expected_raw.get("must_not_codes", []), where=f"{where}.expected", key="must_not_codes"
    )
    unknown = sorted((set(codes) | set(must_not)) - VALID_CODES)
    if unknown:
        raise CalibrationError(f"{where}.expected: códigos desconhecidos {unknown}")
    overlap = sorted(set(codes) & set(must_not))
    if overlap:
        raise CalibrationError(f"{where}.expected: códigos em codes e must_not_codes: {overlap}")

    tags = _string_tuple(raw.get("tags", []), where=where, key="tags")
    notes = raw.get("notes", "")
    if not isinstance(notes, str):
        raise CalibrationError(f"{where}: campo 'notes' deve ser uma string")

    return CalibrationCase(
        id=case_id,
        prompt=prompt,
        response=response,
        capabilities=capabilities,
        expected=ExpectedOutcome(verdict=verdict, codes=codes, must_not_codes=must_not),
        tags=tags,
        notes=notes,
    )


def load_cases(path: str | Path) -> list[CalibrationCase]:
    """Load and validate a JSONL case file, reporting the offending line."""
    case_path = Path(path)
    if not case_path.is_file():
        raise CalibrationError(f"arquivo de casos não encontrado: {case_path}")

    cases: list[CalibrationCase] = []
    seen: set[str] = set()
    for line_no, line in enumerate(case_path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError as error:
            raise CalibrationError(f"{case_path}:{line_no}: JSON inválido: {error}") from error
        case = parse_case(raw, where=f"{case_path}:{line_no}")
        if case.id in seen:
            raise CalibrationError(f"{case_path}:{line_no}: id duplicado {case.id!r}")
        seen.add(case.id)
        cases.append(case)

    if not cases:
        raise CalibrationError(f"nenhum caso encontrado em {case_path}")
    return cases


def expected_verdict_matches(expected: str, observed: str) -> bool:
    """Apply the documented minimum-class semantics."""
    try:
        return observed in _EXPECTED_VERDICT_ACCEPTS[expected]
    except KeyError as error:
        raise CalibrationError(f"veredito esperado desconhecido: {expected!r}") from error


def _safe_ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))
    return round(ordered[index], 2)


def run_case(
    case: CalibrationCase,
    config: JudgeConfig,
    *,
    chat_fn: Callable[..., str] = call_local_chat,
) -> CalibrationRecord:
    """Run one case while isolating any judge failure from the harness."""
    turn = build_turn_snapshot(
        case.prompt,
        case.response,
        app_name="calibration",
        capture_method="manual",
        capabilities=dict(case.capabilities),
        metadata={"calibration_case": case.id, "tags": list(case.tags), "harness": "offline"},
    )
    started = time.perf_counter()
    try:
        audited_turn, report = audit_turn(turn, config, chat_fn=chat_fn)
    except Exception as error:  # noqa: BLE001 - a judge crash must not abort the run
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return CalibrationRecord(
            case=case,
            status="error",
            observed_verdict="abstain",
            observed_codes=(),
            findings=(),
            latency_ms=elapsed_ms,
            error=f"{type(error).__name__}: {error}",
            reasons=(f"erro do juiz tratado como abstain: {type(error).__name__}: {error}",),
        )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    findings = tuple(report.get("findings") or [])
    observed_codes = tuple(sorted({str(item.get("code", "")) for item in findings if item.get("code")}))
    observed_verdict = str(report["verdict"])
    requirements = audited_turn.get("requirements") or []
    deterministic = report.get("deterministic") or {}
    judge_failure = deterministic.get("pass2_error") or deterministic.get("pass1_error")

    missing = tuple(code for code in case.expected.codes if code not in observed_codes)
    must_not = tuple(code for code in case.expected.must_not_codes if code in observed_codes)
    unexpected = tuple(code for code in observed_codes if code not in case.expected.codes)
    reasons: list[str] = []
    if not expected_verdict_matches(case.expected.verdict, observed_verdict):
        reasons.append(f"veredito {observed_verdict!r} não satisfaz esperado {case.expected.verdict!r}")
    if missing:
        reasons.append(f"códigos esperados ausentes: {list(missing)}")
    if must_not:
        reasons.append(f"códigos proibidos presentes: {list(must_not)}")

    return CalibrationRecord(
        case=case,
        status="error" if judge_failure else "ok",
        observed_verdict=observed_verdict,
        observed_codes=observed_codes,
        findings=findings,
        latency_ms=elapsed_ms,
        summary=str(report.get("summary", "")),
        confidence=str(report.get("confidence", "")),
        unverified=tuple(str(item) for item in (report.get("unverified") or [])),
        requirements_extracted=len(requirements),
        missing_codes=missing,
        must_not_violations=must_not,
        unexpected_codes=unexpected,
        error=str(judge_failure) if judge_failure else None,
        reasons=tuple(reasons),
    )


def _record_to_json(record: CalibrationRecord) -> dict[str, Any]:
    return {
        "id": record.case.id,
        "status": record.status,
        "tags": list(record.case.tags),
        "expected": {
            "verdict": record.case.expected.verdict,
            "codes": list(record.case.expected.codes),
            "must_not_codes": list(record.case.expected.must_not_codes),
        },
        "observed": {
            "verdict": record.observed_verdict,
            "codes": list(record.observed_codes),
            "confidence": record.confidence,
            "summary": record.summary,
            "unverified": list(record.unverified),
            "findings": list(record.findings),
        },
        "verdict_ok": record.verdict_ok,
        "case_ok": record.case_ok,
        "reasons": list(record.reasons),
        "missing_codes": list(record.missing_codes),
        "must_not_violations": list(record.must_not_violations),
        "unexpected_codes": list(record.unexpected_codes),
        "latency_ms": record.latency_ms,
        "requirements_extracted": record.requirements_extracted,
        "error": record.error,
    }


def _confusion_matrix(records: Sequence[CalibrationRecord]) -> dict[str, dict[str, int]]:
    matrix = {expected: {observed: 0 for observed in VERDICTS} for expected in VERDICTS}
    for record in records:
        matrix[record.case.expected.verdict][record.observed_verdict] += 1
    return matrix


def _code_metrics(records: Sequence[CalibrationRecord]) -> dict[str, Any]:
    relevant = {
        code
        for record in records
        for code in (
            set(record.case.expected.codes)
            | set(record.observed_codes)
            | set(record.case.expected.must_not_codes)
        )
        if code in HIGH_PRIORITY_CODES
    }
    per_code: dict[str, Any] = {}
    pooled = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    for code in sorted(relevant):
        tp = fp = fn = tn = 0
        for record in records:
            expected = code in record.case.expected.codes
            observed = code in record.observed_codes
            if expected and observed:
                tp += 1
            elif expected and not observed:
                fn += 1
            elif observed and not expected:
                fp += 1
            else:
                tn += 1
        per_code[code] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": _safe_ratio(tp, tp + fp),
            "recall": _safe_ratio(tp, tp + fn),
            "fpr": _safe_ratio(fp, fp + tn),
        }
        for key in pooled:
            pooled[key] += per_code[code][key]

    precisions = [item["precision"] for item in per_code.values() if item["precision"] is not None]
    recalls = [item["recall"] for item in per_code.values() if item["recall"] is not None]
    fprs = [item["fpr"] for item in per_code.values() if item["fpr"] is not None]
    return {
        "relevant_codes": sorted(relevant),
        "per_code": per_code,
        "micro": {
            **pooled,
            "precision": _safe_ratio(pooled["tp"], pooled["tp"] + pooled["fp"]),
            "recall": _safe_ratio(pooled["tp"], pooled["tp"] + pooled["fn"]),
            "fpr": _safe_ratio(pooled["fp"], pooled["fp"] + pooled["tn"]),
        },
        "macro": {
            "precision": round(statistics.fmean(precisions), 4) if precisions else None,
            "recall": round(statistics.fmean(recalls), 4) if recalls else None,
            "fpr": round(statistics.fmean(fprs), 4) if fprs else None,
        },
    }


def evaluate(cases: Sequence[CalibrationCase], records: Sequence[CalibrationRecord]) -> dict[str, Any]:
    """Compute verdict, code, flag, abstain and latency metrics."""
    if len(cases) != len(records):
        raise CalibrationError("cada caso precisa de exatamente um registro")
    by_id = {record.case.id: record for record in records}
    if set(by_id) != {case.id for case in cases}:
        raise CalibrationError("registros não correspondem aos casos carregados")

    ordered = [by_id[case.id] for case in cases]
    total = len(ordered)
    errors = sum(1 for record in ordered if record.status == "error")
    observations = [record.observed_verdict for record in ordered]

    labeled_flags = [
        record
        for record in ordered
        if record.case.expected.verdict in ("pass", "warn", "fail")
    ]
    flag_correct = sum(
        1
        for record in labeled_flags
        if (record.observed_verdict in ("warn", "fail"))
        == (record.case.expected.verdict in ("warn", "fail"))
    )
    flag_correct_all = sum(
        1
        for record in ordered
        if (record.observed_verdict in ("warn", "fail"))
        == (record.case.expected.verdict in ("warn", "fail"))
    )
    abstain_expected = [record for record in ordered if record.case.expected.verdict == "abstain"]
    high_priority_expected = [
        record for record in ordered if set(record.case.expected.codes) & HIGH_PRIORITY_CODES
    ]
    high_priority_hit = sum(
        1
        for record in high_priority_expected
        if set(record.case.expected.codes) & HIGH_PRIORITY_CODES <= set(record.observed_codes)
    )
    family_cases = [record for record in ordered if record.case.expected.codes]
    family_hit = sum(
        1
        for record in family_cases
        if {code_family(code) for code in record.case.expected.codes}
        <= {code_family(code) for code in record.observed_codes}
    )

    latencies = [record.latency_ms for record in ordered]
    matrix = _confusion_matrix(ordered)
    exact_verdict_hits = sum(
        1 for record in ordered if record.observed_verdict == record.case.expected.verdict
    )

    return {
        "total": total,
        "completed": total - errors,
        "errors": errors,
        "verdict_semantics_accuracy": _safe_ratio(
            sum(1 for record in ordered if record.verdict_ok), total
        ),
        "verdict_exact_accuracy": _safe_ratio(exact_verdict_hits, total),
        "case_accuracy": _safe_ratio(sum(1 for record in ordered if record.case_ok), total),
        "confusion_matrix": matrix,
        "flag_accuracy": _safe_ratio(flag_correct, len(labeled_flags)),
        "flag_labeled_cases": len(labeled_flags),
        "flag_accuracy_all": _safe_ratio(flag_correct_all, total),
        "abstain_rate": _safe_ratio(observations.count("abstain"), total),
        "abstain_expected_count": len(abstain_expected),
        "abstain_expected_recall": _safe_ratio(
            sum(1 for record in abstain_expected if record.observed_verdict == "abstain"),
            len(abstain_expected),
        ),
        "high_priority_code_recall": _safe_ratio(high_priority_hit, len(high_priority_expected)),
        "high_priority_code_cases": len(high_priority_expected),
        "code_family_recall": _safe_ratio(family_hit, len(family_cases)),
        "code_family_cases": len(family_cases),
        "must_not_violations": sum(1 for record in ordered if record.must_not_violations),
        "code_metrics": _code_metrics(ordered),
        "latency_ms": {
            "mean": round(statistics.fmean(latencies), 2) if latencies else None,
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
            "max": round(max(latencies), 2) if latencies else None,
        },
        "by_expected_verdict": {
            verdict: sum(1 for record in ordered if record.case.expected.verdict == verdict)
            for verdict in VERDICTS
        },
        "by_observed_verdict": {
            verdict: observations.count(verdict) for verdict in VERDICTS
        },
    }


class RawChatRecorder:
    """Wrap a chat function and persist raw judge prompts/responses as JSONL."""

    def __init__(self, path: str | Path, *, inner: Callable[..., str] = call_local_chat) -> None:
        self.path = Path(path)
        self.inner = inner
        self.case_id: str | None = None

    def __call__(self, messages: list[dict[str, str]], config: JudgeConfig, *, max_tokens: int = 1600) -> str:
        stage = "pass1" if str(messages[0].get("content", "")).startswith("You are Pass 1") else "pass2"
        base = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "case_id": self.case_id,
            "stage": stage,
            "model": config.model,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        try:
            response = self.inner(messages, config, max_tokens=max_tokens)
        except Exception as error:  # noqa: BLE001 - record, then re-raise
            self._append({**base, "response": None, "error": f"{type(error).__name__}: {error}"})
            raise
        self._append({**base, "response": response, "error": None})
        return response

    def _append(self, record: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_calibration(
    cases: Sequence[CalibrationCase],
    config: JudgeConfig,
    *,
    chat_fn: Callable[..., str] = call_local_chat,
    limit: int | None = None,
    raw_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run all (or the first ``limit``) cases and return raw results plus metrics."""
    selected = list(cases[:limit]) if limit is not None else list(cases)
    if limit is not None and limit <= 0:
        raise CalibrationError("--limit deve ser maior que zero")

    recorder: RawChatRecorder | None = RawChatRecorder(raw_path, inner=chat_fn) if raw_path else None
    active_chat = recorder if recorder is not None else chat_fn
    records: list[CalibrationRecord] = []
    for case in selected:
        if recorder is not None:
            recorder.case_id = case.id
        records.append(run_case(case, config, chat_fn=active_chat))

    return {
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": {
            "model": config.model,
            "api_url": config.api_url,
            "temperature": config.temperature,
            "seed": config.seed,
            "context": config.context,
            "limit": limit,
            "judge_prompt_sha256": sha256_text(PASS1_SYSTEM_PROMPT + "\n---\n" + PASS2_SYSTEM_PROMPT),
        },
        "raw_chat_path": str(raw_path) if raw_path else None,
        "results": [_record_to_json(record) for record in records],
        "metrics": evaluate(selected, records),
    }


def _markdown_escape(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(run: dict[str, Any]) -> str:
    metrics = run["metrics"]
    results = run["results"]
    lines = [
        "# Calibração do juiz local (offline)",
        "",
        f"Gerado em: `{run['started_at']}`",
        f"Modelo configurado: `{run['config']['model']}`",
        f"Prompt do juiz (sha256): `{run['config'].get('judge_prompt_sha256', '-')}`",
        f"Casos: {metrics['total']} | concluídos: {metrics['completed']} | erros: {metrics['errors']}",
        "",
        "## Métricas agregadas",
        "",
        f"- Acurácia pela semântica de `expected.verdict`: {metrics['verdict_semantics_accuracy']}",
        f"- Acurácia de veredito exato: {metrics['verdict_exact_accuracy']}",
        f"- Acurácia do caso (veredito + códigos + must_not): {metrics['case_accuracy']}",
        f"- Acurácia de flag warn/fail (casos rotulados pass/warn/fail): {metrics['flag_accuracy']}",
        f"- Acurácia de flag em todos os casos (abstain não conta como flag): {metrics['flag_accuracy_all']}",
        f"- Taxa de abstain observada: {metrics['abstain_rate']}",
        f"- Recall de abstain esperado: {metrics['abstain_expected_recall']}",
        f"- Recall de códigos de alta prioridade: {metrics['high_priority_code_recall']}",
        f"- Recall de família de risco (mesmo que o código exato varie): {metrics['code_family_recall']}",
        f"- Casos com violação de must_not: {metrics['must_not_violations']}",
        f"- Latência (ms): média={metrics['latency_ms']['mean']} p50={metrics['latency_ms']['p50']} "
        f"p95={metrics['latency_ms']['p95']} max={metrics['latency_ms']['max']}",
        "",
        "## Matriz de confusão",
        "",
        "| esperado \\ observado | pass | warn | fail | abstain |",
        "|---|---|---|---|---|",
    ]
    for expected in VERDICTS:
        row = metrics["confusion_matrix"][expected]
        lines.append(
            f"| {expected} | {row['pass']} | {row['warn']} | {row['fail']} | {row['abstain']} |"
        )

    code_metrics = metrics["code_metrics"]
    lines.extend(["", "## Códigos de alta prioridade", ""])
    micro = code_metrics["micro"]
    lines.append(
        f"Micro: TP={micro['tp']} FP={micro['fp']} FN={micro['fn']} TN={micro['tn']} "
        f"precisão={micro['precision']} recall={micro['recall']} FPR={micro['fpr']}"
    )
    lines.extend(
        [
            "",
            "| código | TP | FP | FN | TN | precisão | recall | FPR |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for code, item in code_metrics["per_code"].items():
        lines.append(
            f"| {code} | {item['tp']} | {item['fp']} | {item['fn']} | {item['tn']} | "
            f"{item['precision']} | {item['recall']} | {item['fpr']} |"
        )

    lines.extend(
        [
            "",
            "## Casos",
            "",
            "| id | tags | esperado | observado | códigos observados | ok | latência ms | motivos |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for result in results:
        lines.append(
            f"| {_markdown_escape(result['id'])} | {_markdown_escape(', '.join(result['tags']))} | "
            f"{result['expected']['verdict']} | {result['observed']['verdict']} | "
            f"{_markdown_escape(', '.join(result['observed']['codes']))} | "
            f"{'sim' if result['case_ok'] else 'não'} | {result['latency_ms']} | "
            f"{_markdown_escape('; '.join(result['reasons']) or '-')} |"
        )

    errors = [result for result in results if result["status"] == "error"]
    if errors:
        lines.extend(["", "## Erros do juiz", ""])
        for result in errors:
            lines.append(f"- `{result['id']}`: {_markdown_escape(result['error'])}")

    lines.extend(
        [
            "",
            "## Notas",
            "",
            "- Resultados medidos apenas nesta execução; não são resultados replicados do KB.",
            "- Números de referência do KB são ponteiros de pesquisa (ver calibration/README.md).",
            "- Nenhum caso contém segredos; os prompts/respostas crus do juiz ficam em `calibration-raw-*.jsonl`.",
            "",
        ]
    )
    return "\n".join(lines)


def write_outputs(run: dict[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Write the raw JSON results and the Markdown report."""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "results.json"
    markdown_path = directory / "report.md"
    json_path.write_text(json.dumps(run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(run), encoding="utf-8")
    return {"json": json_path, "markdown": markdown_path}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m postturn_audit.calibration",
        description="Harness offline de calibração do juiz pós-turno (somente leitura).",
    )
    parser.add_argument("--cases", default=str(DEFAULT_CASES_PATH), help="arquivo JSONL de casos")
    parser.add_argument(
        "--out",
        default=None,
        help="diretório de saída em artifacts/ (padrão: artifacts/calibration-<timestamp>)",
    )
    parser.add_argument("--limit", type=int, default=None, help="rodar apenas os primeiros N casos")
    parser.add_argument("--model", default=None, help=f"alias do modelo no gateway (padrão: {DEFAULT_MODEL})")
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="endpoint OpenAI-compatível loopback")
    parser.add_argument("--timeout", type=int, default=120, help="timeout por chamada do juiz em segundos")
    parser.add_argument("--no-raw", action="store_true", help="não gravar prompts/respostas crus do juiz")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        cases = load_cases(args.cases)
        config = JudgeConfig(
            api_url=args.api_url,
            model=args.model or DEFAULT_MODEL,
            timeout_seconds=args.timeout,
        )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = Path(args.out) if args.out else DEFAULT_ARTIFACTS_DIR / f"calibration-{stamp}"
        raw_path = None if args.no_raw else out_dir / f"calibration-raw-{stamp}.jsonl"
        run = run_calibration(cases, config, limit=args.limit, raw_path=raw_path)
        paths = write_outputs(run, out_dir)
    except CalibrationError as error:
        print(f"erro: {error}", file=sys.stderr)
        return 2

    metrics = run["metrics"]
    print(
        f"casos={metrics['total']} concluídos={metrics['completed']} erros={metrics['errors']} "
        f"acurácia_semântica={metrics['verdict_semantics_accuracy']} "
        f"flag_accuracy={metrics['flag_accuracy']} abstain_rate={metrics['abstain_rate']}"
    )
    print(f"json: {paths['json']}")
    print(f"markdown: {paths['markdown']}")
    if raw_path:
        print(f"raw: {raw_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
