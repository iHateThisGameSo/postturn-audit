"""Read-only AT-SPI diagnostics for local GUI applications."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO


def _load_atspi():
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except Exception as error:  # pragma: no cover - depends on desktop session
        raise RuntimeError(
            "AT-SPI unavailable. Run this in the graphical user session, not inside a DBus sandbox."
        ) from error
    return Atspi


def _node_text(node: Any) -> str | None:
    try:
        count = node.get_character_count()
        if count > 0:
            return node.get_text(0, count)
    except Exception:
        pass
    return None


def _safe(call, default=None):
    try:
        return call()
    except Exception:
        return default


def _app_matches(app: Any, target: str) -> bool:
    """Match the application name or any top-level window/frame title (e.g. Codex vs ChatGPT)."""
    target = target.casefold().strip()
    if not target:
        return True
    names = [str(_safe(app.get_name, "") or "")]
    for index in range(_safe(app.get_child_count, 0) or 0):
        child = _safe(lambda i=index: app.get_child_at_index(i))
        if child is not None:
            names.append(str(_safe(child.get_name, "") or ""))
    return any(target in name.casefold() for name in names)


def dump_tree(
    app_filter: str,
    output: TextIO,
    *,
    max_depth: int = 40,
    max_nodes: int = 20000,
    include_text: bool = True,
) -> dict[str, Any]:
    Atspi = _load_atspi()
    desktop = Atspi.get_desktop(0)
    target = app_filter.casefold()
    seen = 0
    apps = 0
    matched_names: list[str] = []

    def walk(node: Any, app_name: str, pid: int | None, depth: int, path: str) -> None:
        nonlocal seen
        if seen >= max_nodes or depth > max_depth:
            return
        seen += 1
        role = _safe(node.get_role_name, "unknown")
        name = _safe(node.get_name, "") or ""
        description = _safe(node.get_description, "") or ""
        text = _node_text(node) if include_text else None
        interfaces = _safe(node.get_interfaces, []) or []
        child_count = _safe(node.get_child_count, 0) or 0
        record = {
            "app": app_name,
            "pid": pid,
            "depth": depth,
            "path": path,
            "role": role,
            "name": name,
            "description": description,
            "text": text,
            "interfaces": interfaces,
            "child_count": child_count,
        }
        output.write(json.dumps(record, ensure_ascii=False) + "\n")
        for index in range(child_count):
            child = _safe(lambda i=index: node.get_child_at_index(i))
            if child is not None:
                walk(child, app_name, pid, depth + 1, f"{path}/{index}")

    for app_index in range(_safe(desktop.get_child_count, 0) or 0):
        app = _safe(lambda i=app_index: desktop.get_child_at_index(i))
        if app is None:
            continue
        app_name = _safe(app.get_name, "") or ""
        if not _app_matches(app, target):
            continue
        apps += 1
        matched_names.append(app_name)
        pid = _safe(app.get_process_id, None)
        walk(app, app_name, pid, 0, f"/app[{app_index}]")

    return {"apps": apps, "nodes": seen, "filter": app_filter, "matched_app_names": matched_names}


def list_apps() -> list[dict[str, Any]]:
    Atspi = _load_atspi()
    desktop = Atspi.get_desktop(0)
    apps: list[dict[str, Any]] = []
    for app_index in range(_safe(desktop.get_child_count, 0) or 0):
        app = _safe(lambda i=app_index: desktop.get_child_at_index(i))
        if app is None:
            continue
        child_names = []
        for child_index in range(min(_safe(app.get_child_count, 0) or 0, 5)):
            child = _safe(lambda i=child_index: app.get_child_at_index(i))
            if child is not None:
                child_names.append(_safe(child.get_name, "") or "")
        apps.append(
            {
                "index": app_index,
                "name": _safe(app.get_name, "") or "",
                "pid": _safe(app.get_process_id, None),
                "child_count": _safe(app.get_child_count, 0) or 0,
                "child_names": child_names,
            }
        )
    return apps


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Dump the read-only AT-SPI tree for a GUI app.")
    parser.add_argument("--app", required=True, help="case-insensitive app name filter")
    parser.add_argument("--out", help="write JSONL here; default stdout")
    parser.add_argument("--max-depth", type=int, default=40)
    parser.add_argument("--max-nodes", type=int, default=20000)
    parser.add_argument("--no-text", action="store_true")
    args = parser.parse_args(argv)

    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            summary = dump_tree(
                args.app,
                handle,
                max_depth=args.max_depth,
                max_nodes=args.max_nodes,
                include_text=not args.no_text,
            )
        print(json.dumps({"summary": summary, "out": str(path)}, ensure_ascii=False))
    else:
        summary = dump_tree(
            args.app,
            sys.stdout,
            max_depth=args.max_depth,
            max_nodes=args.max_nodes,
            include_text=not args.no_text,
        )
        print(json.dumps({"summary": summary}, ensure_ascii=False), file=sys.stderr)
    return 0 if summary["apps"] else 2
