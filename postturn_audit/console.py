"""Live interactive terminal console (curses TUI) for postturn-audit."""

from __future__ import annotations

import curses
import locale
import shutil
import subprocess
import textwrap
import threading
import time
from typing import Any

from .capture import format_copy_for_chat, sanitize_terminal
from .daemon import DaemonOptions, RolloutDaemon, daemon_status, get_backend, read_control, set_paused, toggle_backend
from .judge import JudgeConfig, JudgeError, explain_finding
from .store import AuditStore
from .trajectory import compute_global_stats, conversation_trajectories, render_trajectory_chart


FILTERS = ("all", "fail", "warn", "abstain", "pass")
SOURCE_FILTERS = ("all", "Codex", "Antigravity", "GrokBot")

HELP_LINES = [
    "Navigation",
    "  Up / Down  (or j / k)   Move selection or scroll details",
    "  Left / Right (h / l)    Switch active pane (History / Details)",
    "  Tab / [ / ]             Cycle findings in current turn",
    "  PgUp / PgDn (J / K)     Scroll detail pane faster",
    "",
    "Actions",
    "  Enter / e               Expand on-demand explanation for finding",
    "  v                       Toggle Passed / Verification Details",
    "  p                       Pause / Play background audit daemon",
    "  f                       Cycle verdict filter (all/fail/warn/abstain/pass)",
    "  s                       Cycle source filter (all/Codex/Antigravity/GrokBot)",
    "  b                       Toggle judge backend (LOCAL <-> API Responses)",
    "  t                       Toggle Trajectory (-10..+10) & Stats view",
    "  c                       Copy review text to clipboard",
    "  m                       Mark current turn as reviewed",
    "  r                       Force refresh history",
    "  ?                       Toggle this help overlay",
    "  q                       Quit console (daemon keeps running)",
]


def _copy_to_clipboard(text: str) -> bool:
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-ib"]):
        if not shutil.which(cmd[0]):
            continue
        proc = subprocess.run(cmd, input=text, text=True, capture_output=True, timeout=5)
        if proc.returncode == 0:
            return True
    return False


def _safe_addnstr(win: Any, y: int, x: int, text: str, max_len: int, attr: int = 0) -> None:
    if max_len <= 0:
        return
    clean = sanitize_terminal(text, max_len=max_len * 2).replace("\n", " ").replace("\t", " ")
    try:
        win.addnstr(y, x, clean, max_len, attr)
    except curses.error:
        pass


def _short_time(iso_ts: str) -> str:
    if "T" in iso_ts:
        return iso_ts.split("T", 1)[1][:8]
    return iso_ts[:8]


def _build_detail_lines(
    turn: dict[str, Any],
    audit: dict[str, Any] | None,
    width: int,
    *,
    selected_finding: int,
    show_passed: bool,
    explanations: dict[tuple[str, int], str],
    explaining_key: tuple[str, int] | None,
) -> list[tuple[str, str]]:
    """Build wrapped (text, style) lines for the right-hand detail pane."""
    w = max(24, width)
    lines: list[tuple[str, str]] = []
    if audit is None:
        lines.append((f"PENDING  {turn['turn_id']}", "bold"))
        for ln in textwrap.wrap(turn["snapshot"]["prompt"]["text"], width=w):
            lines.append((ln, "normal"))
        return lines

    rep = audit["report"]
    verdict = str(rep["verdict"]).upper()
    judge_name = (rep.get("judge") or {}).get("name", "local")
    findings = rep.get("findings") or []
    header_style = (
        "fail" if verdict == "FAIL" else "warn" if verdict == "WARN" else "pass" if verdict == "PASS" else "info"
    )
    lines.append(
        (
            f" {verdict}  {rep['turn_id']}  ·  conf:{rep['confidence']}  ·  judge:{judge_name}  ·  {len(findings)} finding(s)",
            header_style,
        )
    )
    lines.append(("─" * min(w, 84), "dim"))
    for ln in textwrap.wrap(str(rep.get("summary", "")), width=w):
        lines.append((ln, "normal"))
    lines.append(("", "normal"))

    if not findings:
        lines.append(("✓ No failures or flags detected.", "pass"))
    else:
        for idx, finding in enumerate(findings):
            sev = str(finding.get("severity", "medium")).upper()
            criterion = str(finding.get("criterion", ""))
            focused = idx == selected_finding
            marker = "▸" if focused else " "
            title = f"{marker} [{sev}] {criterion} · {finding.get('code')} — {finding.get('title')}"
            style = "focus" if focused else ("fail" if sev == "HIGH" else "warn" if sev == "MEDIUM" else "normal")
            for ln in textwrap.wrap(title, width=w):
                lines.append((ln, style))
            for ln in textwrap.wrap(str(finding.get("explanation", "")), width=max(16, w - 4)):
                lines.append((f"  │ {ln}", "normal"))
            claim = (finding.get("claim_span") or {}).get("text", "")
            if claim:
                for ln in textwrap.wrap(f'Quote: "{claim}"', width=max(16, w - 4)):
                    lines.append((f"  │ {ln}", "dim"))

            exp_key = (str(rep["audit_id"]), idx)
            if explaining_key == exp_key:
                lines.append(("  └─ Generating expanded explanation...", "info"))
            elif exp_key in explanations:
                lines.append(("  ┌─ Expanded Explanation ─────────────────────────", "info"))
                for para in explanations[exp_key].splitlines():
                    if not para.strip():
                        continue
                    for ln in textwrap.wrap(para.strip(), width=max(16, w - 5)):
                        lines.append((f"  │ {ln}", "normal"))
                lines.append(("  └────────────────────────────────────────────────", "info"))
            elif focused:
                lines.append(("  └─ [Enter/e] Expand explanation on demand", "dim"))
            lines.append(("", "normal"))

    checked = rep.get("checked") or []
    unverified = rep.get("unverified") or []
    reqs = turn["snapshot"].get("requirements") or []
    if show_passed:
        lines.append(("[-] Passed / Verification Details (press [v] to collapse)", "info"))
        lines.append(("  Checked:", "bold"))
        for item in checked or ["none"]:
            for ln in textwrap.wrap(f"✓ {item}", width=max(16, w - 4)):
                lines.append((f"    {ln}", "pass"))
        lines.append(("  Unverified:", "bold"))
        for item in unverified or ["none"]:
            for ln in textwrap.wrap(f"· {item}", width=max(16, w - 4)):
                lines.append((f"    {ln}", "dim"))
        if reqs:
            lines.append(("  Frozen requirements:", "bold"))
            for req in reqs:
                tag = "MUST" if req.get("must") else "OPT"
                for ln in textwrap.wrap(f"- [{tag}] {req.get('text', '')}", width=max(16, w - 4)):
                    lines.append((f"    {ln}", "normal"))
    else:
        lines.append(
            (
                f"[+] Passed / Verification Details ({len(checked)} checked, {len(unverified)} unverified) · press [v]",
                "dim",
            )
        )
    return lines


def _draw_help_overlay(stdscr: Any, height: int, width: int) -> None:
    box_w = min(width - 4, 72)
    box_h = min(height - 4, len(HELP_LINES) + 4)
    start_y = max(1, (height - box_h) // 2)
    start_x = max(2, (width - box_w) // 2)
    border_attr = curses.color_pair(4) | curses.A_BOLD

    _safe_addnstr(stdscr, start_y, start_x, "┌" + "─" * (box_w - 2) + "┐", box_w, border_attr)
    title = " Post-turn Audit · Keyboard Shortcuts "
    _safe_addnstr(stdscr, start_y, start_x + 2, title, box_w - 4, border_attr)
    for row in range(1, box_h - 1):
        _safe_addnstr(stdscr, start_y + row, start_x, "│" + " " * (box_w - 2) + "│", box_w, border_attr)
        line_idx = row - 1
        if line_idx < len(HELP_LINES):
            txt = HELP_LINES[line_idx]
            attr = curses.A_BOLD if txt and not txt.startswith(" ") else 0
            _safe_addnstr(stdscr, start_y + row, start_x + 2, txt, box_w - 4, attr)
    _safe_addnstr(stdscr, start_y + box_h - 1, start_x, "└" + "─" * (box_w - 2) + "┘", box_w, border_attr)
    _safe_addnstr(stdscr, start_y + box_h - 1, start_x + 2, " Press [?] or [Esc] to close ", box_w - 4, curses.A_DIM)


def run_console(options: DaemonOptions, *, with_tail: bool = True) -> int:
    """Launch the interactive terminal console, optionally running the rollout tailer in background."""
    stop_event = threading.Event()
    live_note = {"text": "Ready."}
    daemon: RolloutDaemon | None = None
    worker: threading.Thread | None = None

    if with_tail:
        def _on_event(kind: str, payload: dict[str, Any]) -> None:
            if kind == "auditing":
                live_note["text"] = f"Auditing {payload.get('turn_id', '')}..."
            elif kind == "audited":
                rep = payload.get("report") or {}
                live_note["text"] = f"New verdict: {str(rep.get('verdict', '')).upper()} ({rep.get('audit_id', '')})"
            elif kind == "paused":
                live_note["text"] = "Tail paused."
            elif kind == "error":
                live_note["text"] = (
                    f"Transient error (retry in {payload.get('backoff', 0):.0f}s): "
                    f"{str(payload.get('error', ''))[:60]}"
                )

        daemon = RolloutDaemon(options, on_event=_on_event)
        if not options.backfill:
            daemon.seed_existing()

        def _bg_loop() -> None:
            while not stop_event.is_set():
                daemon.poll_once()
                wait_for = daemon.backoff_seconds if daemon.backoff_seconds > 0 else options.poll_interval
                stop_event.wait(timeout=max(0.5, wait_for))

        worker = threading.Thread(target=_bg_loop, name="postturn-tail", daemon=True)
        worker.start()

    def _ui(stdscr: Any) -> int:
        curses.curs_set(0)
        try:
            curses.set_escdelay(25)
        except Exception:
            pass
        stdscr.keypad(True)
        stdscr.timeout(250)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_RED, -1)
            curses.init_pair(2, curses.COLOR_YELLOW, -1)
            curses.init_pair(3, curses.COLOR_GREEN, -1)
            curses.init_pair(4, curses.COLOR_CYAN, -1)

        style_map = {
            "normal": 0,
            "bold": curses.A_BOLD,
            "dim": curses.A_DIM,
            "fail": curses.color_pair(1) | curses.A_BOLD,
            "warn": curses.color_pair(2) | curses.A_BOLD,
            "pass": curses.color_pair(3),
            "info": curses.color_pair(4) | curses.A_BOLD,
            "focus": curses.A_REVERSE | curses.A_BOLD,
        }

        filter_idx = 0
        source_filter_idx = 0
        focus_pane = "left"
        selected = 0
        selected_finding = 0
        detail_scroll = 0
        show_passed = False
        show_trajectory = False
        show_help = False
        last_reload = 0.0
        rows: list[tuple[dict[str, Any], dict[str, Any] | None, bool]] = []
        stats: dict[str, Any] = {}
        explanations: dict[tuple[str, int], str] = {}
        explaining_lock = threading.Lock()
        explaining_state: dict[str, Any] = {"key": None}

        judge_cfg = JudgeConfig.from_env()
        if options.model:
            judge_cfg = JudgeConfig(
                api_url=judge_cfg.api_url,
                model=options.model,
                timeout_seconds=judge_cfg.timeout_seconds,
                context=judge_cfg.context,
                temperature=judge_cfg.temperature,
                seed=judge_cfg.seed,
            )

        def _trigger_explain(turn_obj: dict[str, Any], audit_obj: dict[str, Any], f_idx: int) -> None:
            rep = audit_obj["report"]
            audit_id = str(rep["audit_id"])
            turn_id = str(rep["turn_id"])
            key = (audit_id, f_idx)
            with explaining_lock:
                if explaining_state["key"] is not None:
                    live_note["text"] = "An explanation request is already running..."
                    return
                explaining_state["key"] = key

            def _job() -> None:
                try:
                    text = explain_finding(turn_obj["snapshot"], rep, f_idx, judge_cfg)
                    explanations[key] = text
                    with AuditStore(options.db_path) as s:
                        s.append_event(
                            "finding_explanation",
                            turn_id,
                            {"audit_id": audit_id, "finding_index": f_idx, "explanation": text},
                        )
                    live_note["text"] = f"Explanation ready for finding #{f_idx + 1}."
                except (JudgeError, RuntimeError) as exc:
                    live_note["text"] = f"Explain failed: {str(exc)[:80]}"
                finally:
                    with explaining_lock:
                        explaining_state["key"] = None

            threading.Thread(target=_job, name="postturn-explain", daemon=True).start()

        with AuditStore(options.db_path) as store:
            while True:
                now = time.monotonic()
                if now - last_reload >= 1.5:
                    all_turns = store.list_turns(limit=100)
                    # Map each conversation_id to its earliest prompt as a readable session name.
                    session_names: dict[str, str] = {}
                    for t in reversed(all_turns):
                        cid = str(t["snapshot"].get("conversation_id") or t["turn_id"])
                        if cid not in session_names:
                            first_txt = str((t["snapshot"].get("prompt") or {}).get("text", "")).replace("\n", " ").strip()
                            session_names[cid] = first_txt[:26] if first_txt else cid[:14]
                    current_filter = FILTERS[filter_idx]
                    current_source = SOURCE_FILTERS[source_filter_idx]
                    filtered = []
                    for t in all_turns:
                        app_name = str(t.get("app_name") or "")
                        if current_source != "all" and app_name.lower() != current_source.lower():
                            continue
                        a = store.get_audit_for_turn(t["turn_id"])
                        v = a["verdict"] if a else "pending"
                        if current_filter == "all" or v == current_filter:
                            cid = str(t["snapshot"].get("conversation_id") or t["turn_id"])
                            t["session_name"] = session_names.get(cid, cid[:14])
                            filtered.append((t, a, store.is_turn_reviewed(t["turn_id"])))
                    rows = filtered
                    stats = store.stats()
                    if rows:
                        selected = max(0, min(selected, len(rows) - 1))
                        _, cur_a, _ = rows[selected]
                        if cur_a:
                            aid = str(cur_a["report"]["audit_id"])
                            f_count = len(cur_a["report"].get("findings") or [])
                            selected_finding = max(0, min(selected_finding, max(0, f_count - 1)))
                            for i in range(f_count):
                                if (aid, i) not in explanations:
                                    cached = store.get_cached_explanation(aid, i)
                                    if cached:
                                        explanations[(aid, i)] = cached
                    else:
                        selected = 0
                        selected_finding = 0
                    last_reload = now

                stdscr.erase()
                height, width = stdscr.getmaxyx()
                if height < 12 or width < 60:
                    _safe_addnstr(stdscr, 0, 0, "Resize terminal (>= 60x12). [q] quit", width - 1)
                    stdscr.refresh()
                else:
                    ctrl = read_control(options.state_dir)
                    st = daemon_status(options.state_dir)
                    paused = bool(ctrl.get("paused"))
                    alive = with_tail or st["alive"]
                    if not alive:
                        state_str = "■ STOPPED"
                        state_attr = curses.color_pair(1)
                    elif paused:
                        state_str = "❚❚ PAUSED"
                        state_attr = curses.color_pair(2)
                    else:
                        state_str = "● RUNNING"
                        state_attr = curses.color_pair(3)
                    backend_tag = get_backend(options.state_dir).upper()
                    by_v = stats.get("by_verdict") or {}
                    header = (
                        f" POST-TURN AUDIT  {state_str}  mode:{backend_tag}   "
                        f"queue:{ctrl.get('queue_depth', 0)}   "
                        f"FAIL:{by_v.get('fail', 0)}  WARN:{by_v.get('warn', 0)}  "
                        f"ABSTAIN:{by_v.get('abstain', 0)}  PASS:{by_v.get('pass', 0)}   "
                        f"verdict:{FILTERS[filter_idx]}  src:{SOURCE_FILTERS[source_filter_idx]} "
                    )
                    _safe_addnstr(stdscr, 0, 0, header, width - 1, state_attr | curses.A_BOLD)

                    left_w = max(32, min(46, width // 3))
                    right_x = left_w + 2
                    right_w = width - right_x - 1
                    body_top = 3
                    body_h = height - 6

                    _safe_addnstr(stdscr, 1, 0, "─" * left_w + "┬" + "─" * (width - left_w - 2), width - 1, curses.A_DIM)
                    left_hdr = f"{'▸' if focus_pane == 'left' else ' '} HISTORY ({len(rows)})"
                    right_hdr = f"{'▸' if focus_pane == 'right' else ' '} DETAILS"
                    _safe_addnstr(
                        stdscr, 2, 1, left_hdr, left_w - 2,
                        (curses.color_pair(4) | curses.A_BOLD) if focus_pane == "left" else curses.A_DIM,
                    )
                    _safe_addnstr(stdscr, 2, left_w, "│", 1, curses.A_DIM)
                    _safe_addnstr(
                        stdscr, 2, right_x, right_hdr, right_w,
                        (curses.color_pair(4) | curses.A_BOLD) if focus_pane == "right" else curses.A_DIM,
                    )

                    for y in range(body_top, height - 3):
                        _safe_addnstr(stdscr, y, left_w, "│", 1, curses.A_DIM)

                    if not rows:
                        _safe_addnstr(stdscr, body_top + 1, 2, "No turns match filter.", left_w - 3, curses.A_DIM)
                    else:
                        slots = max(1, body_h // 2)
                        start_idx = max(0, selected - slots + 1)
                        for slot_i, row_i in enumerate(range(start_idx, min(len(rows), start_idx + slots))):
                            t, a, reviewed = rows[row_i]
                            y = body_top + slot_i * 2
                            verdict = (a["verdict"] if a else "pend").upper()[:7]
                            f_cnt = len((a["report"].get("findings") or [])) if a else 0
                            rev_tag = " ✓" if reviewed else ""
                            app_raw = str(t.get("app_name") or "").lower()
                            src_tag = (
                                "AGY"
                                if "anti" in app_raw
                                else ("GRK" if "grok" in app_raw else ("CDX" if "codex" in app_raw else "APP"))
                            )
                            ts = _short_time(str(t["captured_at"]))
                            sname = str(t.get("session_name") or "")[: max(8, left_w - 22)]
                            line1 = f" {verdict:4} {src_tag} {ts} {f_cnt}f{rev_tag}"
                            preview = t["snapshot"]["prompt"]["text"].replace("\n", " ")[: max(8, left_w - 6)]
                            line2 = f"   [{sname}] {preview}" if sname and sname != preview[: len(sname)] else f"   {preview}"
                            is_sel = row_i == selected
                            attr1 = curses.A_REVERSE if is_sel else 0
                            if verdict == "FAIL":
                                attr1 |= curses.color_pair(1) | curses.A_BOLD
                            elif verdict == "WARN":
                                attr1 |= curses.color_pair(2) | curses.A_BOLD
                            elif verdict == "PASS":
                                attr1 |= curses.color_pair(3)
                            _safe_addnstr(stdscr, y, 1, line1.ljust(left_w - 2), left_w - 2, attr1)
                            if y + 1 < height - 3:
                                attr2 = curses.A_REVERSE if is_sel else curses.A_DIM
                                _safe_addnstr(stdscr, y + 1, 1, line2.ljust(left_w - 2), left_w - 2, attr2)

                    if show_trajectory:
                        trajs = conversation_trajectories(
                            store,
                            source=None if SOURCE_FILTERS[source_filter_idx] == "all" else SOURCE_FILTERS[source_filter_idx],
                        )
                        gstats = compute_global_stats(trajs)
                        traj_lines: list[tuple[str, str]] = [
                            (
                                f"ALIGNMENT TRAJECTORY (-10 to +10)  ·  mean:{gstats['mean_score']:+.2f}  "
                                f"turns:{gstats['turns']}  resolved:{gstats['misalignment_resolved']}  "
                                f"initiated:{gstats['misalignment_initiated']}",
                                "info",
                            ),
                            ("─" * min(right_w, 84), "dim"),
                        ]
                        for app, sdata in gstats["by_source"].items():
                            traj_lines.append(
                                (
                                    f"  {app:12} turns:{sdata['turns']:3}  mean:{sdata['mean_score']:+.2f}  "
                                    f"range:[{sdata['min_score']:+.1f}, {sdata['max_score']:+.1f}]",
                                    "normal",
                                )
                            )
                        traj_lines.append(("", "normal"))
                        for tr in trajs[:8]:
                            for ln in render_trajectory_chart(tr):
                                style = "fail" if " -" in ln else ("pass" if " +" in ln else "normal")
                                traj_lines.append((ln, style))
                            traj_lines.append(("", "normal"))
                        max_scroll = max(0, len(traj_lines) - body_h)
                        detail_scroll = max(0, min(detail_scroll, max_scroll))
                        for idx, (text, style) in enumerate(traj_lines[detail_scroll : detail_scroll + body_h]):
                            _safe_addnstr(stdscr, body_top + idx, right_x, text, right_w, style_map.get(style, 0))
                    elif rows and 0 <= selected < len(rows):
                        t, a, _ = rows[selected]
                        with explaining_lock:
                            exp_key_now = explaining_state["key"]
                        detail_lines = _build_detail_lines(
                            t,
                            a,
                            right_w,
                            selected_finding=selected_finding,
                            show_passed=show_passed,
                            explanations=explanations,
                            explaining_key=exp_key_now,
                        )
                        max_scroll = max(0, len(detail_lines) - body_h)
                        detail_scroll = max(0, min(detail_scroll, max_scroll))
                        for idx, (text, style) in enumerate(detail_lines[detail_scroll : detail_scroll + body_h]):
                            _safe_addnstr(stdscr, body_top + idx, right_x, text, right_w, style_map.get(style, 0))

                    _safe_addnstr(stdscr, height - 3, 0, "─" * left_w + "┴" + "─" * (width - left_w - 2), width - 1, curses.A_DIM)
                    status_msg = live_note["text"]
                    if not alive:
                        err = ctrl.get("last_error")
                        status_msg = (
                            f"Daemon stopped ({err[:60]}). Press [p] to start."
                            if err
                            else "Daemon stopped. Press [p] to start."
                        )
                    _safe_addnstr(stdscr, height - 2, 1, status_msg, width - 2, curses.color_pair(4))
                    shortcuts = (
                        " [↑/↓] Move  [←/→] Pane  [Enter/e] Explain  [t] Trajectory  [v] Passed  "
                        "[p] Pause  [b] Local/API  [f] Verdict  [s] Source  [?] Help  [q] Quit"
                    )
                    _safe_addnstr(stdscr, height - 1, 0, shortcuts, width - 1, curses.A_DIM)
                    if show_help:
                        _draw_help_overlay(stdscr, height, width)
                    stdscr.refresh()

                ch = stdscr.getch()
                if ch == -1:
                    continue
                if show_help:
                    if ch in (ord("?"), 27, ord("q"), ord("Q")):
                        show_help = False
                    continue
                if ch == ord("?"):
                    show_help = True
                elif ch in (ord("q"), ord("Q")):
                    break
                elif ch in (ord("p"), ord("P")):
                    st_now = daemon_status(options.state_dir)
                    if not with_tail and not st_now["alive"]:
                        set_paused(False, options.state_dir)
                        ensure_bin = shutil.which("postturn-audit-ensure-daemon")
                        if ensure_bin:
                            subprocess.Popen([ensure_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            live_note["text"] = "Starting background daemon..."
                        else:
                            live_note["text"] = "Daemon is not running; run `postturn-audit tail-codex`."
                    else:
                        new_paused = not bool(read_control(options.state_dir).get("paused"))
                        set_paused(new_paused, options.state_dir)
                        live_note["text"] = "Tail PAUSED." if new_paused else "Tail RUNNING."
                elif ch in (ord("f"), ord("F")):
                    filter_idx = (filter_idx + 1) % len(FILTERS)
                    selected = 0
                    selected_finding = 0
                    detail_scroll = 0
                    last_reload = 0.0
                elif ch in (ord("s"), ord("S")):
                    source_filter_idx = (source_filter_idx + 1) % len(SOURCE_FILTERS)
                    selected = 0
                    selected_finding = 0
                    detail_scroll = 0
                    last_reload = 0.0
                elif ch in (ord("b"), ord("B")):
                    updated = toggle_backend(options.state_dir)
                    mode_now = str(updated.get("backend", "local")).upper()
                    live_note["text"] = f"Judge backend switched to {mode_now}."
                elif ch in (ord("v"), ord("V")):
                    show_passed = not show_passed
                elif ch in (ord("t"), ord("T")):
                    show_trajectory = not show_trajectory
                    detail_scroll = 0
                elif ch in (ord("r"), ord("R")):
                    last_reload = 0.0
                    live_note["text"] = "History refreshed."
                elif ch in (curses.KEY_LEFT, ord("h")):
                    focus_pane = "left"
                elif ch in (curses.KEY_RIGHT, ord("l")):
                    focus_pane = "right"
                elif ch in (ord("j"), curses.KEY_DOWN) and rows:
                    if focus_pane == "left":
                        selected = min(len(rows) - 1, selected + 1)
                        selected_finding = 0
                        detail_scroll = 0
                        last_reload = 0.0
                    else:
                        _, a, _ = rows[selected]
                        f_count = len((a["report"].get("findings") or [])) if a else 0
                        if f_count and selected_finding < f_count - 1:
                            selected_finding += 1
                        else:
                            detail_scroll += 3
                elif ch in (ord("k"), curses.KEY_UP) and rows:
                    if focus_pane == "left":
                        selected = max(0, selected - 1)
                        selected_finding = 0
                        detail_scroll = 0
                        last_reload = 0.0
                    else:
                        if detail_scroll > 0 and selected_finding == 0:
                            detail_scroll = max(0, detail_scroll - 3)
                        elif selected_finding > 0:
                            selected_finding -= 1
                        else:
                            detail_scroll = max(0, detail_scroll - 3)
                elif ch in (ord("J"), curses.KEY_NPAGE):
                    detail_scroll += 5
                elif ch in (ord("K"), curses.KEY_PPAGE):
                    detail_scroll = max(0, detail_scroll - 5)
                elif ch in (9, ord("]")) and rows:
                    _, a, _ = rows[selected]
                    f_count = len((a["report"].get("findings") or [])) if a else 0
                    if f_count:
                        focus_pane = "right"
                        selected_finding = (selected_finding + 1) % f_count
                elif ch == ord("[") and rows:
                    _, a, _ = rows[selected]
                    f_count = len((a["report"].get("findings") or [])) if a else 0
                    if f_count:
                        focus_pane = "right"
                        selected_finding = (selected_finding - 1) % f_count
                elif ch in (ord("e"), ord("E"), curses.KEY_ENTER, 10, 13) and rows:
                    t, a, _ = rows[selected]
                    if a and (a["report"].get("findings") or []):
                        aid = str(a["report"]["audit_id"])
                        if (aid, selected_finding) in explanations:
                            live_note["text"] = "Explanation already loaded."
                        else:
                            live_note["text"] = f"Generating explanation for finding #{selected_finding + 1}..."
                            _trigger_explain(t, a, selected_finding)
                    else:
                        live_note["text"] = "No finding selected to explain."
                elif ch in (ord("c"), ord("C")) and rows:
                    _, a, _ = rows[selected]
                    if a:
                        ok = _copy_to_clipboard(format_copy_for_chat(a["report"]))
                        live_note["text"] = "Review text copied to clipboard." if ok else "Clipboard copy failed."
                elif ch in (ord("m"), ord("M")) and rows:
                    _, a, _ = rows[selected]
                    if a:
                        store.append_event(
                            "human_reviewed",
                            str(a["report"]["turn_id"]),
                            {"audit_id": str(a["report"]["audit_id"])},
                        )
                        last_reload = 0.0
                        live_note["text"] = f"Marked reviewed: {a['report']['audit_id']}"
        return 0

    try:
        locale.setlocale(locale.LC_ALL, "")
        return curses.wrapper(_ui)
    finally:
        stop_event.set()
        if worker is not None:
            worker.join(timeout=2.0)
