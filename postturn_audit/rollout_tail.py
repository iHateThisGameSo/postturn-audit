"""Resilient read-only tailer for Codex/ChatGPT Desktop JSONL rollout files."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .judge import build_turn_snapshot
from .store import sha256_text, utc_now


DEFAULT_SESSIONS_DIR = Path.home() / ".codex" / "sessions"
MAX_TOOL_PREVIEW = 800
TOOL_HEAD_CHARS = 250
TOOL_TAIL_CHARS = 550

INTERNAL_BUS_PREFIXES = (
    "[Fulcrum peer ",
    "[SESSION-BRIDGE ",
    "Você tem ",
)


@dataclass
class ExtractedTurn:
    turn_key: str
    session_id: str
    rollout_path: str
    turn_index: int
    prompt: str
    response: str
    model: str
    provider: str
    app_name: str = "Codex"
    capture_method: str = "rollout-jsonl"
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    prior_context: str = ""
    aborted: bool = False

    def to_snapshot(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "rollout_path": self.rollout_path,
            "turn_key": self.turn_key,
            "source_app": self.app_name,
        }
        if self.prior_context:
            meta["prior_context"] = self.prior_context
            meta["artifact_texts"] = [self.prior_context]
        snap = build_turn_snapshot(
            self.prompt,
            self.response,
            app_name=self.app_name,
            capture_method=self.capture_method,
            provider=self.provider,
            model=self.model,
            conversation_id=self.session_id,
            turn_index=self.turn_index,
            capabilities={
                "tool_trace": bool(self.tool_trace),
                "artifacts": False,
                "tests": False,
            },
            metadata=meta,
        )
        if self.aborted:
            snap["turn_state"] = "truncated"
        snap["tool_trace"] = self.tool_trace
        return snap


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    return ""


def _clip(value: Any, limit: int = MAX_TOOL_PREVIEW) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    head = min(TOOL_HEAD_CHARS, limit // 3)
    tail = max(1, limit - head)
    return f"{text[:head]}\n...[truncated {len(text) - limit} chars]...\n{text[-tail:]}"


def _is_internal_bus_ping(text: str) -> bool:
    stripped = text.strip()
    if stripped.startswith(("[Fulcrum peer ", "[SESSION-BRIDGE ")):
        return True
    if stripped.startswith("Você tem ") and "no Fulcrum" in stripped[:120]:
        return True
    return False


def parse_rollout_file(
    path: str | os.PathLike[str],
    *,
    include_bus_pings: bool = False,
) -> list[ExtractedTurn]:
    """Parse a Codex JSONL rollout file into completed user->assistant turns with tool traces.

    Tolerates partial/unflushed trailing lines without raising.
    """
    file_path = Path(path)
    session_id = file_path.stem
    model = "Codex"
    provider = "OpenAI"

    turns: list[ExtractedTurn] = []
    prior_chunks: list[str] = []
    current_tool_raw: list[str] = []
    current_prompt: str | None = None
    current_response: str | None = None
    current_tools: list[dict[str, Any]] = []
    pending_calls: dict[str, dict[str, Any]] = {}
    current_aborted = False
    turn_closed = False
    has_task_lifecycle = False

    def flush_turn() -> None:
        nonlocal current_prompt, current_response, current_tools, pending_calls, current_tool_raw
        nonlocal current_aborted, turn_closed, has_task_lifecycle
        if current_prompt and current_response:
            idx = len(turns)
            key = sha256_text(f"{session_id}:{sha256_text(current_prompt)}:{sha256_text(current_response)}")
            prior_blob = "\n".join(prior_chunks + current_tool_raw)[-32000:] if (prior_chunks or current_tool_raw) else ""
            turns.append(
                ExtractedTurn(
                    turn_key=key,
                    session_id=session_id,
                    rollout_path=str(file_path),
                    turn_index=idx,
                    prompt=current_prompt,
                    response=current_response,
                    model=model,
                    provider=provider,
                    tool_trace=list(current_tools),
                    prior_context=prior_blob,
                    aborted=current_aborted,
                )
            )
            prior_chunks.append(f"{current_prompt}\n{current_response}")
            if len(prior_chunks) > 8:
                del prior_chunks[:-8]
        current_prompt = None
        current_response = None
        current_tools = []
        current_tool_raw = []
        pending_calls = {}
        current_aborted = False
        turn_closed = False
        has_task_lifecycle = False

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
            # Partial line currently being flushed by the writer; ignore safely.
            continue
        if not isinstance(rec, Mapping):
            continue

        rec_type = rec.get("type")
        payload = rec.get("payload")
        if not isinstance(payload, Mapping):
            continue

        if rec_type == "session_meta":
            sid = payload.get("session_id") or payload.get("id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
            mp = payload.get("model_provider")
            if isinstance(mp, str) and mp.strip():
                provider = mp.strip()
        elif rec_type == "turn_context":
            m = payload.get("model")
            if isinstance(m, str) and m.strip():
                model = m.strip()
        elif rec_type == "event_msg":
            ev_type = payload.get("type")
            if ev_type == "task_started":
                has_task_lifecycle = True
                turn_closed = False
            elif ev_type in ("task_complete", "turn_complete"):
                turn_closed = True
                if current_prompt and current_response:
                    flush_turn()
            elif ev_type == "turn_aborted":
                current_aborted = True
                turn_closed = True
                if current_prompt and current_response:
                    flush_turn()
        elif rec_type == "response_item":
            item_type = payload.get("type")
            if item_type == "message":
                role = payload.get("role")
                text = _extract_content_text(payload.get("content"))
                if not text:
                    continue
                if role == "user":
                    # Skip internal injected context wrappers and inter-agent bus pings.
                    if (
                        (text.startswith("<environment_context>") and text.endswith("</environment_context>"))
                        or text.startswith("# AGENTS.md instructions for ")
                        or text.startswith("<permissions instructions>")
                        or (not include_bus_pings and _is_internal_bus_ping(text))
                    ):
                        continue
                    if current_prompt and current_response:
                        flush_turn()
                    elif current_prompt and not current_response:
                        # Consecutive user message before any assistant reply: update prompt.
                        current_prompt = f"{current_prompt}\n{text}"
                        continue
                    current_prompt = text
                elif role == "assistant":
                    phase = payload.get("phase")
                    status = payload.get("status")
                    # Never treat intermediate commentary as the final turn response.
                    if phase == "commentary" or status == "in_progress":
                        continue
                    if current_prompt:
                        current_response = text
                        if phase == "final_answer" or (phase is None and not has_task_lifecycle):
                            turn_closed = True
            elif item_type in ("function_call", "custom_tool_call"):
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                tool_name = str(payload.get("name") or item_type)
                raw_args = payload.get("arguments") if item_type == "function_call" else payload.get("input")
                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
                entry: dict[str, Any] = {
                    "timestamp": rec.get("timestamp"),
                    "tool": tool_name,
                    "arguments": _clip(args_str),
                    "arguments_sha256": sha256_text(args_str),
                    "result": None,
                    "result_sha256": None,
                    "source": "codex-rollout",
                }
                current_tools.append(entry)
                if call_id:
                    pending_calls[call_id] = entry
            elif item_type in ("function_call_output", "custom_tool_call_output"):
                call_id = str(payload.get("call_id") or "")
                raw_out = payload.get("output")
                out_str = raw_out if isinstance(raw_out, str) else json.dumps(raw_out or "", ensure_ascii=False)
                target = pending_calls.get(call_id)
                if target is not None:
                    target["result"] = _clip(out_str)
                    target["result_sha256"] = sha256_text(out_str)
                    current_tool_raw.append(out_str[:8000])

    if current_prompt and current_response and turn_closed:
        flush_turn()
    return turns


def discover_rollout_files(
    sessions_dir: str | os.PathLike[str] | None = None,
    *,
    max_files: int = 20,
) -> list[Path]:
    """Return the most recently modified Codex rollout JSONL files."""
    root = Path(sessions_dir).expanduser() if sessions_dir else Path(
        os.environ.get("POSTTURN_CODEX_SESSIONS_DIR", str(DEFAULT_SESSIONS_DIR))
    ).expanduser()
    if not root.exists():
        return []
    candidates = list(root.rglob("rollout-*.jsonl"))
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[:max_files]


def load_tail_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"audited_keys": [], "file_mtimes": {}, "updated_at": None}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"audited_keys": [], "file_mtimes": {}, "updated_at": None}


def save_tail_state(state_path: Path, state: Mapping[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = dict(state)
    payload["updated_at"] = utc_now()
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)
