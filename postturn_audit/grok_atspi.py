"""Read-only AT-SPI passive turn extractor for Grok Bot desktop."""

from __future__ import annotations

import io
import json
from typing import Any, Iterable, Mapping

from .rollout_tail import ExtractedTurn, _is_internal_bus_ping
from .store import sha256_text


_STOP_BUTTON_HINTS = ("stop", "cancel", "parar", "interromper")
_USER_HINTS = ("you", "você", "voce", "user", "persio")
_ASSISTANT_HINTS = ("grok", "assistant", "veepy", "djeeny", "sunny", "sentry", "forgy", "nerdy")


def _is_streaming(records: list[Mapping[str, Any]]) -> bool:
    for rec in records:
        if rec.get("role") == "push button":
            label = str(rec.get("name") or rec.get("description") or "").strip().lower()
            if label and any(hint in label for hint in _STOP_BUTTON_HINTS):
                return True
    return False


def _infer_role(header: str, fallback: str) -> str:
    low = header.lower()
    if any(h in low for h in _ASSISTANT_HINTS):
        return "assistant"
    if any(h in low for h in _USER_HINTS):
        return "user"
    return fallback


def parse_grok_atspi_records(
    records: Iterable[Mapping[str, Any]],
    *,
    include_bus_pings: bool = False,
) -> list[ExtractedTurn]:
    """Extract completed user->assistant turns from Grok Bot AT-SPI tree records."""
    items = [r for r in records if isinstance(r, Mapping)]
    if not items or _is_streaming(items):
        return []

    # Collect article nodes with their path and text (Chromium/Electron puts text in `name`).
    articles: list[dict[str, Any]] = []
    for rec in items:
        if rec.get("role") != "article":
            continue
        path = str(rec.get("path") or "")
        text = str(rec.get("text") or rec.get("name") or "").strip()
        if not text:
            continue
        articles.append({"path": path, "text": text, "depth": int(rec.get("depth") or 0)})

    if not articles:
        return []

    # Pair outer header articles with nested body articles when present.
    messages: list[tuple[str, str]] = []  # (role, text)
    used_indices: set[int] = set()
    for i, art in enumerate(articles):
        if i in used_indices:
            continue
        nested = [
            (j, other)
            for j, other in enumerate(articles)
            if j != i and other["path"].startswith(art["path"] + "/")
        ]
        if nested:
            # Outer article is the speaker/header; deepest/longest nested article is the body.
            header = art["text"]
            body_idx, body_art = max(nested, key=lambda pair: len(pair[1]["text"]))
            used_indices.add(i)
            for j, _ in nested:
                used_indices.add(j)
            body = body_art["text"]
            fallback = "assistant" if (messages and messages[-1][0] == "user") else "user"
            role = _infer_role(header, fallback)
            messages.append((role, body))
        else:
            # Standalone article (skip tiny timestamp/status chips <= 25 chars if they look like metadata).
            if len(art["text"]) <= 25 and any(ch.isdigit() for ch in art["text"]) and ":" in art["text"]:
                continue
            fallback = "assistant" if (messages and messages[-1][0] == "user") else "user"
            role = _infer_role(art["text"][:30], fallback)
            messages.append((role, art["text"]))

    turns: list[ExtractedTurn] = []
    prior_chunks: list[str] = []
    pending_prompt: str | None = None
    for role, text in messages:
        if role == "user":
            if not include_bus_pings and _is_internal_bus_ping(text):
                pending_prompt = None
                continue
            pending_prompt = text
        elif role == "assistant" and pending_prompt:
            idx = len(turns)
            key = sha256_text(f"grok:{sha256_text(pending_prompt)}:{sha256_text(text)}")
            prior_blob = "\n".join(prior_chunks)[-8000:] if prior_chunks else ""
            turns.append(
                ExtractedTurn(
                    turn_key=key,
                    session_id="grok-bot-atspi",
                    rollout_path="atspi://grok-bot",
                    turn_index=idx,
                    prompt=pending_prompt,
                    response=text,
                    model="Grok",
                    provider="xAI",
                    app_name="GrokBot",
                    capture_method="atspi",
                    prior_context=prior_blob,
                )
            )
            prior_chunks.append(f"{pending_prompt}\n{text}")
            if len(prior_chunks) > 8:
                del prior_chunks[:-8]
            pending_prompt = None
    return turns


def poll_grok_atspi(app_filter: str = "grok-bot") -> list[ExtractedTurn]:
    """Passively snapshot the Grok Bot AT-SPI tree in memory and return completed turns."""
    try:
        from .atspi_capture import dump_tree

        buf = io.StringIO()
        summary = dump_tree(app_filter, buf, max_depth=30, max_nodes=2500, include_text=True)
        if not summary.get("apps"):
            return []
        records = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
        return parse_grok_atspi_records(records)
    except Exception:
        return []
