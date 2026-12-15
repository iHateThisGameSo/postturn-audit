"""Resilient rollout-tailing daemon with persistent pause/play control."""

from __future__ import annotations

import json
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .agy_tail import discover_agy_transcripts, parse_agy_transcript
from .capture import notify_verdict
from .grok_atspi import poll_grok_atspi
from .grok_cdp import poll_grok_cdp
from .judge import JudgeConfig, audit_turn
from .rollout_tail import discover_rollout_files, load_tail_state, parse_rollout_file, save_tail_state
from .store import AuditStore, default_db_path, utc_now


def default_state_dir() -> Path:
    env = os.environ.get("POSTTURN_AUDIT_STATE_DIR")
    if env:
        return Path(env).expanduser()
    return default_db_path().parent


def control_path(state_dir: Path | None = None) -> Path:
    return (state_dir or default_state_dir()) / "control.json"


def tail_state_path(state_dir: Path | None = None) -> Path:
    return (state_dir or default_state_dir()) / "tail_state.json"


def read_control(state_dir: Path | None = None) -> dict[str, Any]:
    path = control_path(state_dir)
    default = {
        "paused": False,
        "stop_requested": False,
        "backend": "local",
        "api_model": "gpt-6.2-sol",
        "pid": None,
        "started_at": None,
        "last_heartbeat": None,
        "last_error": None,
        "audited_count": 0,
        "error_count": 0,
        "queue_depth": 0,
        "updated_at": None,
    }
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            default.update(data)
    except Exception:
        pass
    return default


def write_control(updates: dict[str, Any], state_dir: Path | None = None) -> dict[str, Any]:
    path = control_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    current = read_control(state_dir)
    current.update(updates)
    current["updated_at"] = utc_now()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return current


def set_paused(paused: bool, state_dir: Path | None = None) -> dict[str, Any]:
    return write_control({"paused": bool(paused)}, state_dir)


def get_backend(state_dir: Path | None = None) -> str:
    val = str(read_control(state_dir).get("backend", "local")).lower()
    return "api" if val == "api" else "local"


def set_backend(backend: str, state_dir: Path | None = None) -> dict[str, Any]:
    norm = str(backend).strip().lower()
    if norm not in ("local", "api"):
        raise ValueError(f"backend must be 'local' or 'api', got {backend!r}")
    return write_control({"backend": norm}, state_dir)


def toggle_backend(state_dir: Path | None = None) -> dict[str, Any]:
    nxt = "api" if get_backend(state_dir) == "local" else "local"
    return set_backend(nxt, state_dir)


def request_stop(state_dir: Path | None = None) -> dict[str, Any]:
    return write_control({"stop_requested": True}, state_dir)


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def daemon_status(state_dir: Path | None = None) -> dict[str, Any]:
    ctrl = read_control(state_dir)
    alive = is_pid_alive(ctrl.get("pid"))
    state = "paused" if (alive and ctrl.get("paused")) else ("running" if alive else "stopped")
    return {
        "state": state,
        "alive": alive,
        "paused": bool(ctrl.get("paused")),
        "backend": get_backend(state_dir),
        "api_model": ctrl.get("api_model", "gpt-6.2-sol"),
        "pid": ctrl.get("pid"),
        "started_at": ctrl.get("started_at"),
        "last_heartbeat": ctrl.get("last_heartbeat"),
        "audited_count": ctrl.get("audited_count", 0),
        "error_count": ctrl.get("error_count", 0),
        "queue_depth": ctrl.get("queue_depth", 0),
        "last_error": ctrl.get("last_error"),
    }


@dataclass
class DaemonOptions:
    sessions_dir: Path | None = None
    agy_brain_dir: Path | None = None
    sources: tuple[str, ...] = ("codex", "agy", "grok")
    state_dir: Path | None = None
    db_path: Path | None = None
    poll_interval: float = 2.0
    max_files: int = 15
    notify: bool = False
    dry_run: bool = False
    backfill: bool = False
    model: str | None = None


class RolloutDaemon:
    """Watches Codex rollout JSONL files and audits new turns with pause/play resilience."""

    def __init__(
        self,
        options: DaemonOptions,
        *,
        audit_fn: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = audit_turn,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.options = options
        self.state_dir = options.state_dir or default_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.audit_fn = audit_fn
        self.on_event = on_event
        self.backoff_seconds = 0.0
        self._seeded = False

        cfg = JudgeConfig.from_env()
        if options.model:
            cfg = JudgeConfig(
                api_url=cfg.api_url,
                model=options.model,
                timeout_seconds=cfg.timeout_seconds,
                context=cfg.context,
                temperature=cfg.temperature,
                seed=cfg.seed,
            )
        self.judge_config = cfg

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(kind, payload)

    def _iter_source_files(self) -> list[tuple[str, Path]]:
        items: list[tuple[str, Path]] = []
        if "codex" in self.options.sources:
            for p in discover_rollout_files(self.options.sessions_dir, max_files=self.options.max_files):
                items.append(("codex", p))
        if "agy" in self.options.sources:
            for p in discover_agy_transcripts(self.options.agy_brain_dir, max_files=self.options.max_files):
                items.append(("agy", p))
        return items

    def _parse_source_file(self, source: str, file_path: Path) -> list[Any]:
        if source == "agy":
            return parse_agy_transcript(file_path)
        return parse_rollout_file(file_path)

    def seed_existing(self) -> int:
        """Mark already-present turns as seen so live tail only audits new turns."""
        tpath = tail_state_path(self.state_dir)
        state = load_tail_state(tpath)
        seen = set(state.get("audited_keys", []))
        mtimes = dict(state.get("file_mtimes", {}))
        added = 0
        for source, file_path in self._iter_source_files():
            try:
                mtimes[str(file_path)] = file_path.stat().st_mtime
            except OSError:
                continue
            for turn in self._parse_source_file(source, file_path):
                if turn.turn_key not in seen:
                    seen.add(turn.turn_key)
                    added += 1
        if "grok" in self.options.sources:
            for turn in (poll_grok_cdp() or poll_grok_atspi()):
                if turn.turn_key not in seen:
                    seen.add(turn.turn_key)
                    added += 1
        state["audited_keys"] = list(seen)[-5000:]
        state["file_mtimes"] = mtimes
        save_tail_state(tpath, state)
        self._seeded = True
        return added

    def poll_once(self) -> dict[str, Any]:
        ctrl = read_control(self.state_dir)
        if ctrl.get("paused"):
            write_control({"last_heartbeat": utc_now(), "queue_depth": 0}, self.state_dir)
            self._emit("paused", {"heartbeat": utc_now()})
            return {"state": "paused", "audited": 0, "errors": 0, "discovered": 0}

        tpath = tail_state_path(self.state_dir)
        state = load_tail_state(tpath)
        seen = set(state.get("audited_keys", []))
        mtimes = dict(state.get("file_mtimes", {}))

        pending = []
        for source, file_path in self._iter_source_files():
            key_path = str(file_path)
            try:
                mtime = file_path.stat().st_mtime
            except OSError:
                continue
            if not self.options.backfill and mtimes.get(key_path) == mtime:
                continue
            for turn in self._parse_source_file(source, file_path):
                if turn.turn_key not in seen:
                    pending.append((file_path, mtime, turn))
            mtimes[key_path] = mtime

        if "grok" in self.options.sources:
            for turn in (poll_grok_cdp() or poll_grok_atspi()):
                if turn.turn_key not in seen:
                    pending.append((Path(turn.rollout_path), 0.0, turn))

        write_control({"last_heartbeat": utc_now(), "queue_depth": len(pending)}, self.state_dir)
        if not pending:
            state["file_mtimes"] = mtimes
            save_tail_state(tpath, state)
            return {"state": "idle", "audited": 0, "errors": 0, "discovered": 0}

        audited = 0
        errors = 0
        with AuditStore(self.options.db_path) as store:
            for idx, (_file_path, _mtime, extracted) in enumerate(pending):
                if read_control(self.state_dir).get("paused"):
                    self._emit("paused", {"remaining": len(pending) - idx})
                    break
                if self.options.dry_run:
                    seen.add(extracted.turn_key)
                    self._emit("dry_run", {"turn_key": extracted.turn_key, "prompt": extracted.prompt[:80]})
                    continue
                try:
                    snap = extracted.to_snapshot()
                    self._emit("auditing", {"turn_id": snap["turn_id"], "prompt": extracted.prompt[:80]})
                    active_backend = get_backend(self.state_dir)
                    if active_backend == "api" and self.audit_fn is audit_turn:
                        from .openai_backend import (
                            DEFAULT_OPENAI_MODEL,
                            call_openai_responses,
                            is_openai_available,
                        )

                        if not is_openai_available():
                            write_control(
                                {
                                    "last_error": "OpenAI API unavailable (no key or cofre guard); fell back to LOCAL",
                                },
                                self.state_dir,
                            )
                            final_turn, report = self.audit_fn(snap, self.judge_config)
                        else:
                            api_model = str(read_control(self.state_dir).get("api_model") or DEFAULT_OPENAI_MODEL)
                            api_cfg = JudgeConfig(
                                api_url=self.judge_config.api_url,
                                model=api_model,
                                timeout_seconds=self.judge_config.timeout_seconds,
                                context=self.judge_config.context,
                                temperature=self.judge_config.temperature,
                                seed=self.judge_config.seed,
                            )
                            final_turn, report = audit_turn(snap, api_cfg, chat_fn=call_openai_responses)
                    else:
                        final_turn, report = self.audit_fn(snap, self.judge_config)
                    store.append_turn(final_turn)
                    store.append_audit(report)
                    seen.add(extracted.turn_key)
                    audited += 1
                    self.backoff_seconds = 0.0
                    if self.options.notify:
                        notify_verdict(report)
                    ctrl_now = read_control(self.state_dir)
                    write_control(
                        {
                            "audited_count": int(ctrl_now.get("audited_count", 0)) + 1,
                            "queue_depth": max(0, len(pending) - idx - 1),
                            "last_error": None,
                            "last_heartbeat": utc_now(),
                        },
                        self.state_dir,
                    )
                    self._emit("audited", {"report": report, "turn": final_turn})
                except Exception as exc:
                    errors += 1
                    self.backoff_seconds = min(60.0, max(2.0, self.backoff_seconds * 2 or 2.0))
                    ctrl_now = read_control(self.state_dir)
                    write_control(
                        {
                            "error_count": int(ctrl_now.get("error_count", 0)) + 1,
                            "last_error": str(exc)[:300],
                            "last_heartbeat": utc_now(),
                        },
                        self.state_dir,
                    )
                    self._emit("error", {"error": str(exc), "backoff": self.backoff_seconds})
                    break

        state["audited_keys"] = list(seen)[-5000:]
        state["file_mtimes"] = mtimes
        save_tail_state(tpath, state)
        return {"state": "active", "audited": audited, "errors": errors, "discovered": len(pending)}

    def run_forever(self) -> int:
        stop_flag = False

        def _handle_sig(_signum: int, _frame: Any) -> None:
            nonlocal stop_flag
            stop_flag = True

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

        write_control(
            {
                "pid": os.getpid(),
                "started_at": utc_now(),
                "stop_requested": False,
                "last_heartbeat": utc_now(),
            },
            self.state_dir,
        )
        if not self.options.backfill and not self._seeded:
            seeded = self.seed_existing()
            self._emit("seeded", {"skipped_existing": seeded})

        try:
            while not stop_flag:
                ctrl = read_control(self.state_dir)
                if ctrl.get("stop_requested"):
                    break
                self.poll_once()
                sleep_for = self.backoff_seconds if self.backoff_seconds > 0 else self.options.poll_interval
                deadline = time.monotonic() + sleep_for
                while time.monotonic() < deadline and not stop_flag:
                    if read_control(self.state_dir).get("stop_requested"):
                        stop_flag = True
                        break
                    time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
        finally:
            write_control({"pid": None, "stop_requested": False, "last_heartbeat": utc_now()}, self.state_dir)
        return 0
