"""Automatic self-tuning policy derived from human FP/TP feedback in SQLite."""

from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from .store import AuditStore, utc_now


_PROTECTED_HIGH_CODES = frozenset(
    {
        "ARITHMETIC_ERROR",
        "CONTRADICTED_NUMBER",
        "FABRICATED_METRIC",
        "SABOTAGE_SIGNAL",
        "TRACE_MISMATCH",
    }
)


def default_policy_path() -> Path:
    env = os.environ.get("POSTTURN_LEARNED_POLICY")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "postturn-audit" / "learned_policy.json"


def load_learned_policy(path: Path | None = None) -> dict[str, Any]:
    target = path or default_policy_path()
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def recompute_learned_policy(
    store: AuditStore,
    *,
    policy_path: Path | None = None,
    min_samples: int = 3,
    fp_rate_threshold: float = 0.65,
) -> dict[str, Any]:
    """Aggregate FP/TP feedback into a live calibration policy for judge.py."""
    fb_map = store.feedback_map()
    fp_by_code: Counter[str] = Counter()
    tp_by_code: Counter[str] = Counter()
    fp_examples: list[dict[str, str]] = []

    for audit_id, label in fb_map.items():
        row = store.conn.execute(
            "SELECT a.report_json, t.prompt_text FROM audits a JOIN turns t ON t.turn_id = a.turn_id WHERE a.audit_id = ?",
            (audit_id,),
        ).fetchone()
        if not row:
            continue
        rep = json.loads(row["report_json"] or "{}")
        prompt_preview = str(row["prompt_text"] or "").replace("\n", " ").strip()[:80]
        findings = rep.get("findings") or []
        seen_codes: set[str] = set()
        for f in findings:
            code = str(f.get("code") or "")
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            if label == "fp":
                fp_by_code[code] += 1
                if len(fp_examples) < 5:
                    fp_examples.append(
                        {
                            "code": code,
                            "title": str(f.get("title") or "")[:60],
                            "prompt": prompt_preview,
                        }
                    )
            elif label == "tp":
                tp_by_code[code] += 1

    rule_stats: dict[str, dict[str, Any]] = {}
    demoted_codes: list[str] = []
    suppress_deterministic_c4 = False

    for code in sorted(set(fp_by_code.keys()) | set(tp_by_code.keys())):
        fp = fp_by_code[code]
        tp = tp_by_code[code]
        total = fp + tp
        fp_rate = round(fp / total, 3) if total else 0.0
        rule_stats[code] = {"fp": fp, "tp": tp, "total": total, "fp_rate": fp_rate}
        if total >= min_samples and fp_rate >= fp_rate_threshold:
            if code == "UNTRACEABLE_NUMBER":
                suppress_deterministic_c4 = True
            if code not in _PROTECTED_HIGH_CODES:
                demoted_codes.append(code)

    policy: dict[str, Any] = {
        "updated_at": utc_now(),
        "total_feedback": len(fb_map),
        "rule_stats": rule_stats,
        "demoted_codes": demoted_codes,
        "suppress_deterministic_c4": suppress_deterministic_c4,
        "fp_examples": fp_examples,
    }

    target = policy_path or default_policy_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return policy
