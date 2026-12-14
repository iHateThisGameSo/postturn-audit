"""Terminal watcher for new local audit reports (separate from the remote app)."""

from __future__ import annotations

import sys
import time
from typing import Any, Iterable, Mapping, TextIO

from .capture import notify_verdict, sanitize_terminal
from .store import AuditStore


def collect_new_audits(audits: Iterable[Mapping[str, Any]], seen: set[str]) -> list[Mapping[str, Any]]:
    """Return audits not seen before; mutate seen. Audits must be oldest-to-newest."""
    fresh: list[Mapping[str, Any]] = []
    for audit in audits:
        audit_id = str(audit.get("audit_id", ""))
        if not audit_id or audit_id in seen:
            continue
        seen.add(audit_id)
        fresh.append(audit)
    return fresh


def format_audit_line(audit: Mapping[str, Any]) -> str:
    report = audit.get("report") or {}
    findings = report.get("findings") or []
    codes = ",".join(sorted({sanitize_terminal(f.get("code", ""), 40) for f in findings if f.get("code")})) or "-"
    verdict = sanitize_terminal(report.get("verdict", "?"), 12).upper()
    summary = sanitize_terminal(report.get("summary", ""), 180)
    return (
        f"{sanitize_terminal(report.get('created_at', ''), 32)}  {verdict:7}  "
        f"{sanitize_terminal(audit.get('audit_id', ''), 40)}  [{codes}]  {summary}"
    )


def format_audit_detail(audit: Mapping[str, Any]) -> str:
    report = audit.get("report") or {}
    lines = [format_audit_line(audit)]
    for finding in report.get("findings") or []:
        severity = sanitize_terminal(finding.get("severity", "?"), 10).upper()
        code = sanitize_terminal(finding.get("code", "?"), 40)
        title = sanitize_terminal(finding.get("title", ""), 200)
        explanation = sanitize_terminal(finding.get("explanation", ""), 500)
        claim = sanitize_terminal((finding.get("claim_span") or {}).get("text", ""), 300)
        line = f"  - [{severity}] {code} {title}: {explanation}"
        if claim:
            line += f' (trecho: "{claim}")'
        lines.append(line)
    unverified = report.get("unverified") or []
    if unverified:
        lines.append("  não verificado: " + "; ".join(sanitize_terminal(item, 160) for item in unverified))
    return "\n".join(lines)


def watch(
    store: AuditStore,
    *,
    interval: float = 2.0,
    notify: bool = False,
    last: int = 0,
    once: bool = False,
    out: TextIO | None = None,
) -> int:
    """Follow the local audit DB. Existing audits are silent; only new ones are printed."""
    output = out or sys.stdout
    seen: set[str] = set()
    existing = list(reversed(store.list_audits(limit=50)))
    if last > 0:
        for audit in existing[-last:]:
            print(format_audit_detail(audit), file=output)
    seen.update(str(audit["audit_id"]) for audit in existing)
    print(f"Observando {store.path} (novos relatórios; Ctrl-C para sair)", file=output, flush=True)
    if once:
        return 0
    while True:
        current = list(reversed(store.list_audits(limit=50)))
        for audit in collect_new_audits(current, seen):
            print(format_audit_detail(audit), file=output, flush=True)
            if notify:
                notify_verdict(audit["report"])
        time.sleep(max(interval, 0.2))
