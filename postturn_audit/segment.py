"""Experimental offline segmenter for AT-SPI JSONL dumps.

The segmenter reconstructs the accessibility tree from ``atspi_capture.py``
output and extracts user/assistant messages using only observable structure.
It never talks to the audited application, the GPU, or a remote provider.

The heuristics are deliberately conservative: when the tree does not expose a
message label or role hint, a block is returned with role ``unknown`` rather
than guessing who wrote it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, TextIO

UI_ROLES = {
    "alert",
    "button",
    "canvas",
    "check box",
    "check menu item",
    "combo box",
    "dialog",
    "icon",
    "image",
    "menu",
    "menu bar",
    "menu item",
    "push button",
    "radio button",
    "radio menu item",
    "scroll bar",
    "separator",
    "slider",
    "spin button",
    "status bar",
    "toggle button",
    "tool bar",
    "toolbar",
    "tooltip",
}

BUTTON_ROLES = {"button", "push button", "toggle button"}

CONTENT_ROLES = {
    "article",
    "block quote",
    "caption",
    "code",
    "heading",
    "label",
    "link",
    "list item",
    "math",
    "paragraph",
    "section",
    "static text",
    "table cell",
    "text",
}

NAME_TEXT_ROLES = CONTENT_ROLES | {"unknown"}

LABEL_ROLES = {
    "article",
    "heading",
    "label",
    "link",
    "list item",
    "paragraph",
    "static text",
    "text",
}

STREAMING_STOP_NAMES = {
    "parar",
    "parar de gerar",
    "parar de gerar resposta",
    "parar resposta",
    "parar streaming",
    "stop",
    "stop generating",
    "stop generating response",
    "stop response",
    "stop streaming",
}

LABEL_WITH_VERB_RE = re.compile(
    r"^(?P<who>you|o\s+chatgpt|chatgpt|assistant|voc[eê]|voce|assistente)"
    r"\s+(?P<verb>said|disse)\s*:?\s*(?P<rest>.*)$",
    re.IGNORECASE,
)
LABEL_WITH_COLON_RE = re.compile(
    r"^(?P<who>you|o\s+chatgpt|chatgpt|assistant|voc[eê]|voce|assistente)"
    r"\s*:\s*(?P<rest>.*)$",
    re.IGNORECASE,
)
USER_HINT_RE = re.compile(
    r"\b(you|user|voc[eê]|voce|usu[aá]rio|usuario|prompt|pergunta)\b",
    re.IGNORECASE,
)
ASSISTANT_HINT_RE = re.compile(
    r"\b(assistant|chatgpt|gpt|model|modelo|assistente|response|resposta|answer)\b",
    re.IGNORECASE,
)
TRAILING_PUNCTUATION = " \t\r\n.:;…"

MAX_WARNINGS = 200


@dataclass
class Node:
    path: str
    role: str
    name: str = ""
    description: str = ""
    text: str | None = None
    depth: int = 0
    interfaces: tuple[str, ...] = ()
    child_count: int = 0
    line_no: int = 0
    children: list["Node"] = field(default_factory=list)
    parent: "Node | None" = None
    order: int = 0


@dataclass
class ParseResult:
    nodes: list[Node]
    roots: list[Node]
    warnings: list[str]
    stats: dict[str, Any]


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = (
        value.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u00a0", " ")
        .replace("\u200b", "")
        .replace("\ufeff", "")
    )
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in value.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _normal_key(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _role_key(node: Node) -> str:
    return _clean_text(node.role).casefold()


def _warn(warnings: list[str], message: str) -> None:
    if message not in warnings and len(warnings) < MAX_WARNINGS:
        warnings.append(message)


def _path_key(path: str) -> tuple[tuple[int, Any], ...]:
    key: list[tuple[int, Any]] = []
    for part in path.split("/"):
        if not part:
            continue
        match = re.search(r"\[(\d+)\]$", part)
        if match:
            key.append((0, int(match.group(1))))
        elif part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part))
    return tuple(key)


def _expected_depth(path: str) -> int:
    return max(0, len([part for part in path.split("/") if part]) - 1)


def parse_records(records: Iterable[dict[str, Any]]) -> ParseResult:
    warnings: list[str] = []
    stats: dict[str, Any] = {
        "records": 0,
        "nodes": 0,
        "roots": 0,
        "invalid_records": 0,
        "missing_paths": 0,
        "missing_parents": 0,
        "depth_mismatches": 0,
        "child_count_mismatches": 0,
        "apps": {},
    }
    by_path: dict[str, Node] = {}
    order_records: list[Node] = []
    anonymous: dict[int, str] = {}
    anonymous_children: Counter[str] = Counter()

    for index, record in enumerate(records, start=1):
        stats["records"] += 1
        if not isinstance(record, dict):
            stats["invalid_records"] += 1
            _warn(warnings, f"record {index}: not a JSON object; skipped")
            continue
        line_no = record.get("_line", index)
        try:
            line_no = int(line_no)
        except (TypeError, ValueError):
            line_no = index
        raw_path = record.get("path")
        raw_depth = record.get("depth")
        depth = raw_depth if isinstance(raw_depth, int) and raw_depth >= 0 else None

        path = _clean_text(raw_path) if isinstance(raw_path, str) else ""
        if path and not path.startswith("/"):
            _warn(warnings, f"line {line_no}: path {path!r} lacked leading '/'")
            path = "/" + path
        if not path:
            stats["missing_paths"] += 1
            if depth is None:
                _warn(warnings, f"line {line_no}: missing path and depth; skipped")
                continue
            if depth == 0:
                path = f"/anon[{line_no}]"
            elif (depth - 1) in anonymous:
                parent = anonymous[depth - 1]
                child_index = anonymous_children[parent]
                anonymous_children[parent] += 1
                path = f"{parent}/{child_index}"
            else:
                _warn(
                    warnings,
                    f"line {line_no}: missing path and no anonymous parent at depth {depth - 1}",
                )
                path = f"/anon[{line_no}]"
            anonymous[depth] = path
            _warn(warnings, f"line {line_no}: synthesized path {path!r} from depth")

        if path in by_path:
            _warn(warnings, f"line {line_no}: duplicate path {path!r}; kept first node")
            continue

        expected = _expected_depth(path)
        if depth is not None and depth != expected:
            stats["depth_mismatches"] += 1
            _warn(
                warnings,
                f"line {line_no}: depth {depth} disagrees with path depth {expected} "
                f"for {path!r}",
            )

        raw_interfaces = record.get("interfaces")
        interfaces = ()
        if isinstance(raw_interfaces, (list, tuple)):
            interfaces = tuple(str(item) for item in raw_interfaces)
        raw_child_count = record.get("child_count")
        child_count = (
            raw_child_count
            if isinstance(raw_child_count, int) and raw_child_count >= 0
            else 0
        )
        node = Node(
            path=path,
            role=_clean_text(record.get("role")) or "unknown",
            name=_clean_text(record.get("name")),
            description=_clean_text(record.get("description")),
            text=_clean_text(record.get("text")) or None,
            depth=expected,
            interfaces=interfaces,
            child_count=child_count,
            line_no=line_no,
        )
        by_path[path] = node
        order_records.append(node)

    roots: list[Node] = []
    for node in order_records:
        if node.path == "/" or node.path.count("/") == 1:
            roots.append(node)
            continue
        parent_path = node.path.rsplit("/", 1)[0]
        parent = by_path.get(parent_path)
        if parent is None:
            stats["missing_parents"] += 1
            _warn(
                warnings,
                f"line {node.line_no}: missing parent {parent_path!r} for {node.path!r}; "
                "kept node as an orphan root",
            )
            roots.append(node)
            continue
        node.parent = parent
        parent.children.append(node)

    for node in order_records:
        node.children.sort(key=lambda child: _path_key(child.path))
        actual = len(node.children)
        if node.child_count != actual:
            stats["child_count_mismatches"] += 1
            if actual < node.child_count:
                detail = "possible truncation or max-node cut"
            else:
                detail = "dump exposed more children than declared"
            _warn(
                warnings,
                f"line {node.line_no}: {node.path!r} declares {node.child_count} "
                f"children but {actual} were dumped ({detail})",
            )

    roots.sort(key=lambda root: _path_key(root.path))
    order = 0

    def assign(node: Node, depth: int) -> None:
        nonlocal order
        node.depth = depth
        node.order = order
        order += 1
        for child in node.children:
            assign(child, depth + 1)

    for root in roots:
        assign(root, 0)

    nodes = sorted(order_records, key=lambda node: node.order)
    apps = Counter(root.name for root in roots if root.name)
    stats["apps"] = dict(apps)
    stats["nodes"] = len(nodes)
    stats["roots"] = len(roots)
    return ParseResult(nodes=nodes, roots=roots, warnings=warnings, stats=stats)


def parse_jsonl(text: str) -> ParseResult:
    warnings: list[str] = []
    records: list[dict[str, Any]] = []
    invalid_lines = 0
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        line = line.lstrip("\ufeff")
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as error:
            invalid_lines += 1
            _warn(
                warnings,
                f"line {line_no}: invalid JSON ({error.msg}); skipped, dump may be truncated",
            )
            continue
        if not isinstance(value, dict):
            invalid_lines += 1
            _warn(warnings, f"line {line_no}: JSON value is not an object; skipped")
            continue
        value["_line"] = line_no
        records.append(value)
    result = parse_records(records)
    result.warnings[:0] = warnings
    result.stats["lines"] = len(lines)
    result.stats["invalid_lines"] = invalid_lines
    result.stats["truncated"] = invalid_lines > 0
    return result


def load_dump(path: str | Path) -> ParseResult:
    return parse_jsonl(Path(path).read_text(encoding="utf-8", errors="replace"))


def iter_nodes(nodes: Iterable[Node]) -> Iterable[Node]:
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def _node_from_mapping(mapping: dict[str, Any], parent_path: str, index: int, depth: int) -> Node:
    path = _clean_text(mapping.get("path"))
    if not path:
        path = f"{parent_path}/{index}" if parent_path else f"/nested[{index}]"
    raw_children = mapping.get("children")
    children = raw_children if isinstance(raw_children, list) else []
    raw_child_count = mapping.get("child_count")
    child_count = (
        raw_child_count
        if isinstance(raw_child_count, int) and raw_child_count >= 0
        else len(children)
    )
    node = Node(
        path=path,
        role=_clean_text(mapping.get("role")) or "unknown",
        name=_clean_text(mapping.get("name")),
        description=_clean_text(mapping.get("description")),
        text=_clean_text(mapping.get("text")) or None,
        depth=depth,
        child_count=child_count,
    )
    for child_index, child_mapping in enumerate(children):
        if not isinstance(child_mapping, dict):
            continue
        child = _node_from_mapping(child_mapping, path, child_index, depth + 1)
        child.parent = node
        node.children.append(child)
    return node


def _nested_roots(items: list[dict[str, Any]]) -> list[Node]:
    roots = [_node_from_mapping(item, "", index, 0) for index, item in enumerate(items)]
    order = 0

    def assign(node: Node) -> None:
        nonlocal order
        node.order = order
        order += 1
        for child in node.children:
            assign(child)

    for root in roots:
        assign(root)
    return roots


def _coerce_roots(tree: Any) -> list[Node]:
    if isinstance(tree, ParseResult):
        return tree.roots
    if isinstance(tree, Node):
        return [tree]
    if isinstance(tree, dict):
        if isinstance(tree.get("children"), list):
            return _nested_roots([tree])
        return parse_records([tree]).roots
    if isinstance(tree, (str, bytes)):
        raise TypeError("expected a node tree, not text; use load_dump/parse_jsonl")
    try:
        items = list(tree)
    except TypeError as error:
        raise TypeError(f"cannot interpret {type(tree).__name__} as AT-SPI nodes") from error
    if not items:
        return []
    if all(isinstance(item, Node) for item in items):
        roots = [item for item in items if item.parent is None]
        return roots or items
    if all(isinstance(item, dict) for item in items):
        if any(isinstance(item.get("children"), list) for item in items):
            return _nested_roots(items)
        return parse_records(items).roots
    raise TypeError("mixed node representations are not supported")


def _flat_nodes(tree: Any) -> list[Node]:
    if isinstance(tree, ParseResult):
        return tree.nodes
    roots = _coerce_roots(tree)
    return list(iter_nodes(roots))


def _is_ui(node: Node) -> bool:
    return _role_key(node) in UI_ROLES


def _is_button(node: Node) -> bool:
    return _role_key(node) in BUTTON_ROLES


def _content_text(node: Node) -> str:
    role = _role_key(node)
    if node.text:
        return node.text
    if role in NAME_TEXT_ROLES and node.name:
        return node.name
    return ""


def _extract_texts(
    nodes: Iterable[Node], skip_paths: set[str] | None = None
) -> list[tuple[Node, str]]:
    skip_paths = skip_paths or set()
    collected: list[tuple[Node, str]] = []

    def visit(node: Node) -> None:
        if _is_ui(node):
            return
        before = len(collected)
        for child in node.children:
            visit(child)
        child_count = len(collected) - before
        if child_count or node.path in skip_paths:
            return
        text = _content_text(node)
        if text:
            collected.append((node, text))

    for node in nodes:
        visit(node)

    seen: set[str] = set()
    result: list[tuple[Node, str]] = []
    for node, text in collected:
        key = _normal_key(text)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append((node, text))
    result.sort(key=lambda item: item[0].order)
    return result


def _join_texts(items: Iterable[str]) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = _clean_text(item)
        key = _normal_key(cleaned)
        if cleaned and key not in seen:
            seen.add(key)
            parts.append(cleaned)
    return "\n".join(parts).strip()


def _streaming_indicator(node: Node) -> bool:
    role = _role_key(node)
    values = (node.name, node.text or "", node.description)
    if _is_button(node):
        for value in values:
            key = _normal_key(value).rstrip(TRAILING_PUNCTUATION)
            if key in STREAMING_STOP_NAMES:
                return True
            if key.startswith("stop generating") or key.startswith("parar de gerar"):
                return True
    if role in {"label", "static text", "status bar", "text"}:
        for value in values:
            key = _normal_key(value).rstrip(TRAILING_PUNCTUATION)
            if key in {"parar", "parar de gerar", "stop", "stop generating"}:
                return True
    return False


def detect_streaming(nodes: Any) -> bool:
    """Return True when a visible stop-generating control or indicator exists.

    The heuristic only accepts button-like roles whose accessible name is one of
    the known stop labels (Portuguese or English), or a label/status indicator
    with an exact stop label. A disabled/hidden control is indistinguishable in
    the current dump format, so this is a hint, not proof of an active stream.
    """

    return any(_streaming_indicator(node) for node in _flat_nodes(nodes))


def _label_info(node: Node) -> tuple[str, str, str] | None:
    if _is_ui(node) and _role_key(node) not in LABEL_ROLES:
        return None
    role = _role_key(node)
    if role not in LABEL_ROLES:
        return None
    candidates = (node.text or "", node.name, node.description)
    for index, value in enumerate(candidates):
        cleaned = _clean_text(value)
        if not cleaned:
            continue
        match = LABEL_WITH_VERB_RE.match(cleaned) or LABEL_WITH_COLON_RE.match(cleaned)
        if not match:
            continue
        who = _normal_key(match.group("who"))
        if who in {"you", "você", "voce"}:
            label_role = "user"
        else:
            label_role = "assistant"
        rest = _clean_text(match.group("rest"))
        inline_body = ""
        for other_index, other in enumerate(candidates):
            if other_index == index:
                continue
            other_text = _clean_text(other)
            if not other_text or _normal_key(other_text) == _normal_key(cleaned):
                continue
            if LABEL_WITH_VERB_RE.match(other_text) or LABEL_WITH_COLON_RE.match(
                other_text
            ):
                continue
            inline_body = other_text
            break
        return label_role, rest, inline_body
    return None


def _contains(ancestor: Node, node: Node) -> bool:
    current: Node | None = node
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def _subtree_label_counts(roots: Iterable[Node], labels: set[str]) -> dict[str, int]:
    counts: dict[str, int] = {}

    def count(node: Node) -> int:
        total = 1 if node.path in labels else 0
        for child in node.children:
            total += count(child)
        counts[node.path] = total
        return total

    for root in roots:
        count(root)
    return counts


def _collect_after_label(
    label: Node, next_label: Node | None, skip_paths: set[str]
) -> list[tuple[Node, str]]:
    collected: list[tuple[Node, str]] = []
    current = label
    while current.parent is not None:
        parent = current.parent
        siblings = parent.children
        try:
            index = siblings.index(current)
        except ValueError:
            break
        for sibling in siblings[index + 1 :]:
            if next_label is not None and _contains(sibling, next_label):
                break
            if sibling.path in skip_paths:
                break
            collected.extend(_extract_texts([sibling], skip_paths))
        current = parent
        if next_label is not None and _contains(current, next_label):
            break
    return collected


def _labeled_messages(
    roots: list[Node], warnings: list[str] | None
) -> list[dict[str, Any]]:
    all_nodes = list(iter_nodes(roots))
    labels: list[tuple[Node, str, str, str]] = []
    for node in all_nodes:
        info = _label_info(node)
        if info is not None:
            role, rest, inline_body = info
            labels.append((node, role, rest, inline_body))
    if not labels:
        return []

    label_paths = {node.path for node, _, _, _ in labels}
    counts = _subtree_label_counts(roots, label_paths)
    messages: list[dict[str, Any]] = []
    for index, (node, role, rest, inline_body) in enumerate(labels):
        next_label = labels[index + 1][0] if index + 1 < len(labels) else None
        scope = node if counts.get(node.path, 0) <= 1 else None
        parent = node.parent
        while scope is not None and parent is not None and counts.get(parent.path, 0) == 1:
            scope = parent
            parent = parent.parent
        extracted = _extract_texts([scope], label_paths) if scope is not None else []
        confidence = "high"
        reason = f"label:{_normal_key(node.text or node.name)}"
        if not extracted and not rest and not inline_body:
            confidence = "medium"
            extracted = _collect_after_label(node, next_label, label_paths)
            reason = f"label-boundary:{_normal_key(node.text or node.name)}"
        text = _join_texts([rest, inline_body, *(item[1] for item in extracted)])
        paths = []
        for item_node, _ in extracted:
            if item_node.path not in paths:
                paths.append(item_node.path)
        if rest or inline_body:
            paths.insert(0, node.path)
        if not text:
            if warnings is not None:
                _warn(
                    warnings,
                    f"line {node.line_no}: label {node.text or node.name!r} has no "
                    "extractable body; skipped",
                )
            continue
        messages.append(
            {
                "role": role,
                "text": text,
                "paths": paths,
                "confidence": confidence,
                "reason": reason,
            }
        )
    return messages


def _group_sibling_runs(nodes: list[Node]) -> list[list[Node]]:
    ordered = sorted(nodes, key=lambda node: node.order)
    groups: list[list[Node]] = []
    for node in ordered:
        if not groups:
            groups.append([node])
            continue
        previous = groups[-1][-1]
        same_parent = previous.parent is node.parent
        adjacent = False
        if same_parent and node.parent is not None:
            siblings = node.parent.children
            try:
                adjacent = siblings.index(node) == siblings.index(previous) + 1
            except ValueError:
                adjacent = False
        if same_parent and adjacent:
            groups[-1].append(node)
        else:
            groups.append([node])
    return groups


def _role_hint(node: Node) -> str | None:
    candidates = [node.name, node.description]
    current = node.parent
    steps = 0
    while current is not None and steps < 3:
        role = _role_key(current)
        if role in {"application", "document web", "frame"}:
            break
        candidates.extend([current.name, current.description])
        current = current.parent
        steps += 1
    for value in candidates:
        cleaned = _clean_text(value)
        if not cleaned:
            continue
        if ASSISTANT_HINT_RE.search(cleaned):
            return "assistant"
        if USER_HINT_RE.search(cleaned):
            return "user"
    return None


def _fallback_messages(
    roots: list[Node], warnings: list[str] | None
) -> list[dict[str, Any]]:
    all_nodes = list(iter_nodes(roots))
    articles = []
    for node in all_nodes:
        if _role_key(node) != "article" or _is_ui(node):
            continue
        if any(_role_key(ancestor) == "article" for ancestor in _ancestors(node)):
            continue
        if _extract_texts([node]):
            articles.append(node)

    blocks: list[tuple[list[Node], str, bool]] = []
    if len(articles) >= 2:
        blocks = [([article], "article", True) for article in articles]
    elif len(articles) == 1:
        article = articles[0]
        paragraphs = [
            node
            for node in iter_nodes([article])
            if _role_key(node) == "paragraph" and _extract_texts([node])
        ]
        groups = _group_sibling_runs(paragraphs)
        if len(groups) >= 2:
            blocks = [(group, "paragraph", False) for group in groups]
        else:
            blocks = [([article], "article", True)]
    else:
        paragraphs = [
            node
            for node in all_nodes
            if _role_key(node) == "paragraph" and not _is_ui(node) and _extract_texts([node])
        ]
        groups = _group_sibling_runs(paragraphs)
        if groups:
            blocks = [(group, "paragraph", False) for group in groups]
        else:
            texts = [
                node
                for node in all_nodes
                if _role_key(node) == "static text" and not _is_ui(node) and _content_text(node)
            ]
            blocks = [(group, "static-text", False) for group in _group_sibling_runs(texts)]

    messages: list[dict[str, Any]] = []
    for block_nodes, kind, is_article in blocks:
        extracted = _extract_texts(block_nodes)
        text = _join_texts(item[1] for item in extracted)
        if not text:
            continue
        role = _role_hint(block_nodes[0])
        if role is None:
            role = "unknown"
            confidence = "low"
        else:
            confidence = "medium" if is_article else "low"
        reason = f"{kind}-fallback"
        if role != "unknown":
            reason += f":role-hint={role}"
        if warnings is not None and role == "unknown":
            _warn(
                warnings,
                f"{kind} fallback produced an unlabeled block at line "
                f"{block_nodes[0].line_no}; role is unknown",
            )
        messages.append(
            {
                "role": role,
                "text": text,
                "paths": [node.path for node, _ in extracted],
                "confidence": confidence,
                "reason": reason,
            }
        )
    return messages


def _ancestors(node: Node) -> Iterable[Node]:
    current = node.parent
    while current is not None:
        yield current
        current = current.parent


def segment_messages(tree: Any, warnings: list[str] | None = None) -> list[dict[str, Any]]:
    """Extract message blocks from an AT-SPI tree.

    Returns a list of dicts with role, text, paths, confidence and reason. The
    primary strategy uses accessibility labels; the secondary one uses article
    or sibling paragraph/static-text blocks. UI nodes are never concatenated into
    message text.
    """

    roots = _coerce_roots(tree)
    messages = _labeled_messages(roots, warnings)
    if messages:
        return messages
    return _fallback_messages(roots, warnings)


def latest_complete_turn(
    messages: list[dict[str, Any]], *, streaming: bool = False
) -> dict[str, Any] | None:
    """Return the last complete user -> assistant turn, or None.

    ``turn_index`` is the zero-based index of the user message in ``messages``.
    Consecutive assistant blocks after a prompt are joined. Unknown-role blocks
    break a pair rather than being treated as either speaker. If ``streaming`` is
    true the latest response is considered incomplete and None is returned.
    """

    if streaming:
        return None
    latest: dict[str, Any] | None = None
    user_index: int | None = None
    user_text = ""
    assistant_parts: list[str] = []

    def finish() -> None:
        nonlocal latest, user_index, user_text, assistant_parts
        if user_index is not None and assistant_parts:
            response = _join_texts(assistant_parts)
            if response:
                latest = {
                    "prompt": user_text,
                    "response": response,
                    "turn_index": user_index,
                }
        user_index = None
        user_text = ""
        assistant_parts = []

    for index, message in enumerate(messages):
        role = message.get("role")
        text = _clean_text(message.get("text"))
        if role == "user":
            finish()
            if text:
                user_index = index
                user_text = text
        elif role == "assistant":
            if user_index is not None and text:
                assistant_parts.append(text)
        else:
            finish()
    finish()
    return latest


def segment_dump(path: str | Path) -> dict[str, Any]:
    parsed = load_dump(path)
    warnings = list(parsed.warnings)
    messages = segment_messages(parsed.roots, warnings)
    streaming = detect_streaming(parsed.roots)
    latest = latest_complete_turn(messages, streaming=streaming)
    stats = dict(parsed.stats)
    stats.update(
        {
            "messages": len(messages),
            "streaming": streaming,
            "roles": dict(Counter(message["role"] for message in messages)),
            "warnings": len(warnings),
        }
    )
    return {
        "messages": messages,
        "latest_turn": latest,
        "streaming": streaming,
        "stats": stats,
        "warnings": warnings,
    }


def _short(text: str, limit: int = 700) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip() + "…"


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Segment an AT-SPI JSONL dump into user/assistant messages."
    )
    parser.add_argument("--file", required=True, help="JSONL dump from dump-atspi")
    parser.add_argument("--json", action="store_true", help="print full JSON result")
    args = parser.parse_args(argv)
    output = stdout or sys.stdout
    try:
        report = segment_dump(args.file)
    except OSError as error:
        print(f"error: cannot read {args.file}: {error}", file=sys.stderr)
        return 1
    except (TypeError, ValueError) as error:
        print(f"error: cannot parse {args.file}: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2), file=output)
    else:
        stats = report["stats"]
        print(f"file: {args.file}", file=output)
        print(
            f"nodes: {stats['nodes']}  roots: {stats['roots']}  "
            f"messages: {stats['messages']}  streaming: "
            f"{'yes' if report['streaming'] else 'no'}",
            file=output,
        )
        for message in report["messages"]:
            preview = _short(message["text"], 200).replace("\n", " / ")
            print(
                f"- [{message['role']}/{message['confidence']}] {preview}",
                file=output,
            )
        latest = report["latest_turn"]
        if latest is None:
            print("latest complete turn: none", file=output)
        else:
            print(f"latest complete turn: index {latest['turn_index']}", file=output)
            print(f"  prompt: {_short(latest['prompt'])}", file=output)
            print(f"  response: {_short(latest['response'])}", file=output)
        if report["warnings"]:
            print(f"warnings: {report['warnings']}", file=output)
            for warning in report["warnings"][:10]:
                print(f"  ! {warning}", file=output)
    return 0 if report["latest_turn"] is not None else 2


if __name__ == "__main__":
    raise SystemExit(main())
