"""Experimental live AT-SPI watcher: read-only polling of the audited window."""

from __future__ import annotations

import io
import sys
import time
from typing import Any, Callable, Mapping, TextIO

from .atspi_capture import dump_tree
from .capture import sanitize_terminal
from .segment import detect_streaming, latest_complete_turn, parse_jsonl, segment_messages
from .store import sha256_text


AuditFn = Callable[[str, str], Mapping[str, Any]]


def turn_key(turn: Mapping[str, Any]) -> str:
    return sha256_text(f"{turn.get('prompt', '')}\0{turn.get('response', '')}")


def poll_once(
    dump_text: str,
    last_key: str | None,
    audit_fn: AuditFn,
    *,
    out: TextIO | None = None,
    dry_run: bool = False,
) -> str | None:
    """Segment one dump; audit a new complete turn at most once. Returns the new key."""
    output = out or sys.stdout
    parsed = parse_jsonl(dump_text)
    messages = segment_messages(parsed.roots)
    streaming = detect_streaming(parsed.roots)
    turn = latest_complete_turn(messages, streaming=streaming)
    if turn is None:
        return last_key
    key = turn_key(turn)
    if key == last_key:
        return last_key
    prompt = str(turn["prompt"])
    response = str(turn["response"])
    if dry_run:
        print(
            f"[dry-run] turn_index={turn['turn_index']} prompt={sanitize_terminal(prompt, 160)!r} "
            f"response={sanitize_terminal(response, 200)!r}",
            file=output,
            flush=True,
        )
        return key
    try:
        report = audit_fn(prompt, response)
    except Exception as error:  # noqa: BLE001 - keep the watcher alive; retry next poll
        print(f"[erro] auditoria falhou: {sanitize_terminal(error, 300)}", file=output, flush=True)
        return last_key
    verdict = sanitize_terminal(report.get("verdict", "?"), 12).upper()
    audit_id = sanitize_terminal(report.get("audit_id", "-"), 40)
    summary = sanitize_terminal(report.get("summary", ""), 240)
    print(f"[{verdict}] {audit_id} {summary}", file=output, flush=True)
    return key


def watch_atspi(
    *,
    app: str = "ChatGPT",
    interval: float = 4.0,
    once: bool = False,
    dry_run: bool = False,
    initial_key: str | None = None,
    audit_fn: AuditFn,
    dump_fn: Callable[[], tuple[Mapping[str, Any], str]] | None = None,
    out: TextIO | None = None,
    max_depth: int = 40,
    max_nodes: int = 20000,
) -> int:
    """Poll the read-only AT-SPI tree and audit each new complete turn."""
    output = out or sys.stdout

    def live_dump() -> tuple[Mapping[str, Any], str]:
        buffer = io.StringIO()
        summary = dump_tree(app, buffer, max_depth=max_depth, max_nodes=max_nodes, include_text=True)
        return summary, buffer.getvalue()

    source = dump_fn or live_dump
    last_key: str | None = initial_key
    empty_reported = False
    saw_text = False
    print(f"Observando AT-SPI de {app!r} (somente leitura; Ctrl-C para sair)", file=output, flush=True)
    while True:
        try:
            summary, text = source()
        except Exception as error:  # noqa: BLE001 - session bus can come and go
            print(f"[erro] AT-SPI indisponível: {sanitize_terminal(error, 300)}", file=output, flush=True)
            if once:
                return 1
            time.sleep(max(interval, 1.0))
            continue
        if not text:
            if not empty_reported:
                print(
                    "[aviso] a árvore AT-SPI está vazia. Ative toolkit-accessibility e reabra o app; "
                    "ou use `postturn-audit audit-clipboard`.",
                    file=output,
                    flush=True,
                )
                empty_reported = True
        else:
            empty_reported = False
            saw_text = True
        last_key = poll_once(text, last_key, audit_fn, out=output, dry_run=dry_run)
        if once:
            return 0 if saw_text and last_key is not None else 2
        time.sleep(max(interval, 1.0))
