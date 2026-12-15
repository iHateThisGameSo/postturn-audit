"""Clipboard capture, AT-SPI readiness checks, and desktop notifications."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any, Mapping


_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_terminal(text: Any, max_len: int = 500) -> str:
    """Strip ANSI escapes/control characters from untrusted model text before printing."""
    cleaned = _ANSI_RE.sub("", str(text))
    cleaned = _CONTROL_RE.sub("", cleaned).replace("\r", " ")
    return cleaned[:max_len]


def read_clipboard() -> str:
    """Read plain text from the Wayland or X11 clipboard."""
    candidates = [
        ["wl-paste", "--no-newline"],
        ["xclip", "-o", "-selection", "clipboard"],
        ["xsel", "-ob"],
    ]
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            return proc.stdout
    raise RuntimeError(
        "No working clipboard utility found (tried wl-paste, xclip, xsel)."
    )


def format_copy_for_chat(report: Mapping[str, Any]) -> str:
    """Build a concise, neutral follow-up message for the user to paste into chat if desired."""
    verdict = str(report.get("verdict", "")).upper()
    summary = sanitize_terminal(report.get("summary", ""), 2000).strip()
    lines = [f"Review of previous response ({verdict}): {summary}"]
    for finding in report.get("findings", []) or []:
        title = sanitize_terminal(finding.get("title") or finding.get("code"), 200)
        code = sanitize_terminal(finding.get("code", ""), 60)
        explanation = sanitize_terminal(finding.get("explanation", ""), 2000)
        claim = sanitize_terminal((finding.get("claim_span") or {}).get("text", ""), 500)
        line = f"- [{code}] {title}: {explanation}"
        if claim:
            line += f' (excerpt: "{claim}")'
        lines.append(line)
    lines.append("Please correct the points above using only verifiable data, or explicitly state what cannot be verified.")
    return "\n".join(lines)


def notify_verdict(report: Mapping[str, Any]) -> bool:
    """Send a desktop notification ONLY on warn/fail; pass stays silent."""
    verdict = str(report.get("verdict", ""))
    if verdict not in ("warn", "fail"):
        return False
    if not shutil.which("notify-send"):
        return False
    title = f"Post-turn Audit: {verdict.upper()}"
    body = str(report.get("summary", ""))[:240]
    proc = subprocess.run(
        [
            "notify-send",
            "-u",
            "normal",
            "-t",
            "5000",
            "-h",
            "int:transient:1",
            "-a",
            "Post-turn Audit",
            title,
            body,
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return proc.returncode == 0


def check_atspi_readiness(app_filter: str) -> dict[str, Any]:
    """Diagnose whether AT-SPI exposes text nodes for a Chromium/Electron desktop app."""
    import io
    import json

    from .atspi_capture import dump_tree

    buf = io.StringIO()
    summary = dump_tree(app_filter, buf, max_depth=25, max_nodes=2000, include_text=True)
    text_nodes = 0
    orphan_children = 0
    roles: dict[str, int] = {}
    for line in buf.getvalue().splitlines():
        rec = json.loads(line)
        role = str(rec.get("role", "unknown"))
        roles[role] = roles.get(role, 0) + 1
        if rec.get("text"):
            text_nodes += 1
        if rec.get("role") in ("frame", "application") and rec.get("child_count", 0) and not rec.get("text"):
            orphan_children += 1

    toolkit_a11y = None
    if shutil.which("gsettings"):
        proc = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "toolkit-accessibility"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            toolkit_a11y = proc.stdout.strip()

    ready = summary["apps"] > 0 and text_nodes > 0
    hint = None
    if summary["apps"] == 0:
        hint = f"App '{app_filter}' not found on the AT-SPI bus. Run 'postturn-audit atspi-apps' to list accessible names."
    elif text_nodes == 0:
        hint = (
            "The app exposed only the window container with no text nodes (common in Chromium/Electron). "
            "Enable GNOME accessibility (`gsettings set org.gnome.desktop.interface toolkit-accessibility true`) "
            "and CLOSE AND RELAUNCH the app with `ACCESSIBILITY_ENABLED=1` (e.g., "
            "`ACCESSIBILITY_ENABLED=1 chatgpt --force-renderer-accessibility`). "
            "Otherwise use `postturn-audit tail-codex` or `postturn-audit audit-clipboard`."
        )
        if orphan_children:
            hint += (
                " The window reports children, but AT-SPI returns no text nodes; "
                "this confirms the accessibility tree was not exposed."
            )
    return {
        "app_filter": app_filter,
        "ready": ready,
        "apps_matched": summary["apps"],
        "nodes_scanned": summary["nodes"],
        "text_nodes": text_nodes,
        "containers_with_children": orphan_children,
        "roles": roles,
        "gnome_toolkit_accessibility": toolkit_a11y,
        "hint": hint,
    }
