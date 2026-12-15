"""Resilient read-only tailer for Antigravity (AGY) JSONL transcripts."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

from .rollout_tail import ExtractedTurn, _clip, _is_internal_bus_ping
from .store import sha256_text


DEFAULT_AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _extract_user_request(raw: str) -> str:
    match = _USER_REQUEST_RE.search(raw)
    if match:
        return match.group(1).strip()
    return raw.strip()


def parse_agy_transcript(
    path: str | os.PathLike[str],
    *,
    include_bus_pings: bool = False,
) -> list[ExtractedTurn]:
    """Parse an Antigravity transcript.jsonl into completed user->assistant turns with tool traces."""
    file_path = Path(path)
    # Path layout: .../brain/<conversation-id>/.system_generated/logs/transcript.jsonl
    session_id = file_path.parent.parent.parent.name or file_path.stem
    model = "Antigravity"
    provider = "Google"

    turns: list[ExtractedTurn] = []
    prior_chunks: list[str] = []
    current_prompt: str | None = None
    current_tools: list[dict[str, Any]] = []
    pending_tool_idx: int | None = None

    def flush_turn(response_text: str) -> None:
        nonlocal current_prompt, current_tools, pending_tool_idx
        if current_prompt and response_text:
            idx = len(turns)
            key = sha256_text(f"agy:{session_id}:{sha256_text(current_prompt)}:{sha256_text(response_text)}")
            prior_blob = "\n".join(prior_chunks)[-8000:] if prior_chunks else ""
            turns.append(
                ExtractedTurn(
                    turn_key=key,
                    session_id=session_id,
                    rollout_path=str(file_path),
                    turn_index=idx,
                    prompt=current_prompt,
                    response=response_text,
                    model=model,
                    provider=provider,
                    app_name="Antigravity",
                    tool_trace=list(current_tools),
                    prior_context=prior_blob,
                )
            )
            prior_chunks.append(f"{current_prompt}\n{response_text}")
            if len(prior_chunks) > 8:
                del prior_chunks[:-8]
        current_prompt = None
        current_tools = []
        pending_tool_idx = None

    try:
        raw_lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, Mapping):
            continue

        rec_type = rec.get("type")
        source = rec.get("source")
        status = rec.get("status")

        if rec_type == "USER_INPUT" and source == "USER_EXPLICIT":
            raw_content = str(rec.get("content") or "")
            prompt_text = _extract_user_request(raw_content)
            if not prompt_text:
                continue
            if not include_bus_pings and _is_internal_bus_ping(prompt_text):
                continue
            current_prompt = prompt_text
            current_tools = []
            pending_tool_idx = None
        elif rec_type == "PLANNER_RESPONSE":
            m = rec.get("model")
            if isinstance(m, str) and m.strip():
                model = m.strip()
            tool_calls = rec.get("tool_calls") or []
            content = str(rec.get("content") or "").strip()
            if tool_calls and current_prompt:
                for call in tool_calls:
                    if not isinstance(call, Mapping):
                        continue
                    name = str(call.get("name") or "tool")
                    args_obj = call.get("args") or {}
                    args_str = args_obj if isinstance(args_obj, str) else json.dumps(args_obj, ensure_ascii=False)
                    current_tools.append(
                        {
                            "timestamp": rec.get("created_at"),
                            "tool": name,
                            "arguments": _clip(args_str),
                            "arguments_sha256": sha256_text(args_str),
                            "result": None,
                            "result_sha256": None,
                            "source": "agy-transcript",
                        }
                    )
                    pending_tool_idx = len(current_tools) - 1
            elif content and status == "DONE" and current_prompt:
                # Final turn response (no further tool calls in this step).
                flush_turn(content)
        elif rec_type == "GENERIC" and current_prompt and pending_tool_idx is not None:
            raw_out = str(rec.get("content") or "")
            if raw_out and 0 <= pending_tool_idx < len(current_tools):
                target = current_tools[pending_tool_idx]
                if target["result"] is None:
                    target["result"] = _clip(raw_out)
                    target["result_sha256"] = sha256_text(raw_out)

    return turns


def discover_agy_transcripts(
    brain_dir: str | os.PathLike[str] | None = None,
    *,
    max_files: int = 15,
) -> list[Path]:
    """Return the most recently modified Antigravity transcript.jsonl files."""
    root = Path(brain_dir).expanduser() if brain_dir else Path(
        os.environ.get("POSTTURN_AGY_BRAIN_DIR", str(DEFAULT_AGY_BRAIN_DIR))
    ).expanduser()
    if not root.exists():
        return []
    candidates = list(root.glob("*/.system_generated/logs/transcript.jsonl"))
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[:max_files]
