"""2-Tab Live Dashboard TUI (curses) for postturn-audit: [1] Triage 24h + [2] Provider/Session Tree."""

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
from .learning import recompute_learned_policy
from .store import AuditStore
from .trajectory import (
    _bar_for_score,
    build_provider_tree,
    compute_dashboard_metrics,
    render_trajectory_chart,
    triage_24h_items,
)


HELP_LINES = [
    "Tabs",
    "  1                       Triage 24h (active FAIL / WARN queue)",
    "  2                       Tree (Provider -> Session -> Turn + Charts)",
    "  Tab                     Switch between Tab 1 and Tab 2",
    "",
    "Navigation",
    "  Up / Down  (or j / k)   Move selection or scroll details",
    "  Left / Right (h / l)    Collapse/expand tree or switch pane",
    "  Space / Enter           Expand/collapse node (Tree) or Explain finding",
    "  [ / ]                   Cycle findings in current turn",
    "  PgUp / PgDn (J / K)     Scroll detail pane",
    "",
    "Actions",
    "  e                       Expand on-demand explanation for finding",
    "  v                       Toggle Passed / Verification Details",
    "  p                       Pause / Play background audit daemon",
    "  b                       Toggle judge backend (LOCAL <-> API Responses)",
    "  c                       Copy review text to clipboard",
    "  m                       Mark current turn as reviewed",
    "  r                       Force refresh",
    "  ?                       Toggle this help overlay",
    "  q                       Quit dashboard (daemon keeps running)",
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


def _src_tag(app_name: str) -> str:
    low = app_name.lower()
    if "anti" in low or "agy" in low or "gemini" in low:
        return "GEM"
    if "grok" in low:
        return "GRK"
    if "codex" in low or "chatgpt" in low:
        return "GPT"
    return "APP"


def _conf_tag(conf: str) -> str:
    low = (conf or "").lower()
    if low == "high":
        return "hi"
    if low == "medium":
        return "md"
    if low == "low":
        return "lo"
    return "?"


def _judge_tag(model: str) -> str:
    low = (model or "").lower()
    if low.startswith(("gpt-", "o1", "o3", "o4")):
        return "API"
    return "LOC"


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
    """Build wrapped (text, style) lines for the right-hand turn detail pane."""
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


def _flatten_tree(
    tree: list[dict[str, Any]],
    expanded_providers: set[str],
    expanded_sessions: set[str],
    *,
    hide_abstain: bool = True,
) -> list[dict[str, Any]]:
    """Flatten Provider -> Session -> Turn hierarchy into navigable visible rows."""
    rows: list[dict[str, Any]] = []
    for pnode in tree:
        pname = pnode["provider"]
        p_open = pname in expanded_providers
        rows.append({"kind": "provider", "id": pname, "open": p_open, "data": pnode})
        if not p_open:
            continue
        for snode in pnode["sessions"]:
            sid = snode["conversation_id"]
            s_open = sid in expanded_sessions
            rows.append({"kind": "session", "id": sid, "open": s_open, "data": snode, "provider": pname})
            if not s_open:
                continue
            for turn_num, pt in enumerate(snode["points"]):
                if hide_abstain and pt.get("verdict") == "abstain":
                    continue
                rows.append({"kind": "turn", "id": pt["turn_id"], "turn_num": turn_num, "data": pt, "session": snode})
    return rows


def _draw_dashboard(
    stdscr: Any,
    dash: dict[str, Any],
    ctrl: dict[str, Any],
    height: int,
    width: int,
    style_map: dict[str, int],
) -> None:
    """Render the full-width 2-column executive Dashboard tab."""
    body_top = 3
    body_bottom = height - 3
    mid = width // 2
    left_w = mid - 2
    right_x = mid + 2
    right_w = width - right_x - 1

    _safe_addnstr(stdscr, 2, 0, "─" * mid + "┬" + "─" * (width - mid - 2), width - 1, curses.A_DIM)
    for y in range(body_top, body_bottom):
        _safe_addnstr(stdscr, y, mid, "│", 1, curses.A_DIM)

    # LEFT COLUMN: 24h Pulse + Provider Scorecard
    y = body_top
    c24 = dash.get("counts_24h") or {}
    mean = float(dash.get("mean_score_24h", 0.0))
    pulse_style = style_map["pass"] if mean >= 4.0 else (style_map["warn"] if mean >= 0.0 else style_map["fail"])

    _safe_addnstr(stdscr, y, 2, "24H ALIGNMENT PULSE", left_w, style_map["info"])
    y += 1
    bar = _bar_for_score(mean, half_width=12)
    _safe_addnstr(stdscr, y, 2, f"-10 {bar} +10   {mean:+5.1f}", left_w, pulse_style)
    y += 1
    _safe_addnstr(
        stdscr,
        y,
        2,
        f"Turns: {dash.get('total_24h', 0)}   FAIL: {c24.get('fail', 0)}   WARN: {c24.get('warn', 0)}   "
        f"PASS: {c24.get('pass', 0)}   ABST: {c24.get('abstain', 0)}",
        left_w,
        style_map["bold"],
    )
    y += 1
    js = dash.get("judge_split") or {}
    fb = dash.get("feedback") or {}
    fp_n, tp_n = int(fb.get("fp", 0)), int(fb.get("tp", 0))
    prec_str = f"{round(100 * tp_n / (tp_n + fp_n))}% prec" if (tp_n + fp_n) else "no labels yet"
    _safe_addnstr(
        stdscr,
        y,
        2,
        f"Judges: LOCAL={js.get('LOCAL', 0)}  API={js.get('API', 0)}   Feedback: {tp_n} TP / {fp_n} FP ({prec_str})",
        left_w,
        style_map["dim"],
    )
    y += 2

    if y < body_bottom:
        _safe_addnstr(stdscr, y, 2, "PROVIDER SCORECARD (24h)", left_w, style_map["info"])
        y += 1
    providers = dash.get("providers") or []
    if not providers and y < body_bottom:
        _safe_addnstr(stdscr, y, 2, "No provider activity in the last 24h.", left_w, style_map["dim"])
    for p in providers:
        if y >= body_bottom:
            break
        pbar = _bar_for_score(float(p["mean_score"]), half_width=6)
        scored_n = int(p["fail"]) + int(p["warn"]) + int(p["pass"])
        pstyle = style_map["pass"] if p["fail"] == 0 and p["mean_score"] >= 3.0 else (style_map["fail"] if p["fail"] > 0 else style_map["warn"])
        row = f"{p['provider'][:10]:<10} {pbar} {p['mean_score']:+5.1f} (n={scored_n}) {p['fail']}F/{p['warn']}W/{p['pass']}P"
        _safe_addnstr(stdscr, y, 2, row, left_w, pstyle)
        y += 1

    # RIGHT COLUMN: Hotspots + Degrading / High-Risk Sessions
    ry = body_top
    _safe_addnstr(stdscr, ry, right_x, "TOP MISALIGNMENT HOTSPOTS (24h)", right_w, style_map["info"])
    ry += 1
    hotspots = dash.get("hotspots") or []
    if not hotspots and ry < body_bottom:
        _safe_addnstr(stdscr, ry, right_x, "✓ No findings recorded in the last 24h.", right_w, style_map["pass"])
        ry += 1
    max_cnt = max((h["count"] for h in hotspots), default=1)
    for h in hotspots:
        if ry >= body_bottom - 4:
            break
        bw = max(1, int(round(h["count"] / max_cnt * 10)))
        fp_tag = f" ({h['fp']} FP)" if h.get("fp") else ""
        line = f"{'█' * bw:<10} {h['count']:>3}  {h['label'][:right_w - 22]}{fp_tag}"
        _safe_addnstr(stdscr, ry, right_x, line, right_w, style_map["warn"])
        ry += 1

    ry += 1
    if ry < body_bottom:
        _safe_addnstr(stdscr, ry, right_x, "DEGRADING & HIGH-RISK SESSIONS", right_w, style_map["info"])
        ry += 1
    hot_sessions = dash.get("hot_sessions") or []
    if not hot_sessions and ry < body_bottom:
        _safe_addnstr(stdscr, ry, right_x, "✓ No degrading or failing sessions.", right_w, style_map["pass"])
    for s in hot_sessions:
        if ry >= body_bottom:
            break
        tr_arrow = {"improving": "↗", "degrading": "↘", "stable": "→"}.get(str(s.get("trend", "stable")), "→")
        ctag = _conf_tag(str(s.get("last_confidence", "")))
        ts = _short_time(str(s.get("last_captured_at") or ""))
        line = f"[{s['last_score']:+4.1f}{tr_arrow} {ctag}] {_src_tag(s['app_name'])} {s['session_name'][:right_w - 28]} ({ts})"
        st_attr = style_map["fail"] if s["last_score"] < 0 else style_map["warn"]
        _safe_addnstr(stdscr, ry, right_x, line, right_w, st_attr)
        ry += 1


def _draw_help_overlay(stdscr: Any, height: int, width: int) -> None:
    box_w = min(width - 4, 74)
    box_h = min(height - 4, len(HELP_LINES) + 4)
    start_y = max(1, (height - box_h) // 2)
    start_x = max(2, (width - box_w) // 2)
    border_attr = curses.color_pair(4) | curses.A_BOLD

    _safe_addnstr(stdscr, start_y, start_x, "┌" + "─" * (box_w - 2) + "┐", box_w, border_attr)
    _safe_addnstr(stdscr, start_y, start_x + 2, " Post-turn Audit · Dashboard Shortcuts ", box_w - 4, border_attr)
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
    """Launch the 2-tab live dashboard TUI."""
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
                live_note["text"] = f"Transient error (retry in {payload.get('backoff', 0):.0f}s)"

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

        active_tab = 1  # 1 = Triage 24h, 2 = Provider/Session Tree
        focus_pane = "left"
        triage_idx = 0
        tree_idx = 0
        selected_finding = 0
        detail_scroll = 0
        show_passed = False
        hide_abstain = True
        show_help = False
        last_reload = 0.0

        triage_data: dict[str, Any] = {"total_24h": 0, "counts": {}, "mean_score_24h": 0.0, "items": []}
        provider_tree: list[dict[str, Any]] = []
        dash_data: dict[str, Any] = {}
        fb_map: dict[str, str] = {}
        expanded_providers: set[str] = {"ChatGPT", "Gemini", "Grok Bots"}
        expanded_sessions: set[str] = set()
        tree_rows: list[dict[str, Any]] = []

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
                    triage_data = triage_24h_items(store, hours=24, include_clean=False)
                    provider_tree = build_provider_tree(store)
                    dash_data = compute_dashboard_metrics(store, hours=24)
                    fb_map = store.feedback_map()
                    for p in provider_tree:
                        expanded_providers.add(p["provider"])
                    tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions, hide_abstain=hide_abstain)
                    if triage_data["items"]:
                        triage_idx = max(0, min(triage_idx, len(triage_data["items"]) - 1))
                    else:
                        triage_idx = 0
                    if tree_rows:
                        tree_idx = max(0, min(tree_idx, len(tree_rows) - 1))
                    else:
                        tree_idx = 0
                    last_reload = now

                # Determine currently focused turn/audit for right pane actions
                active_turn: dict[str, Any] | None = None
                active_audit: dict[str, Any] | None = None
                if active_tab == 1 and triage_data["items"]:
                    it = triage_data["items"][triage_idx]
                    active_turn, active_audit = it["turn"], it["audit"]
                elif active_tab == 2 and tree_rows and tree_rows[tree_idx]["kind"] == "turn":
                    tid = tree_rows[tree_idx]["id"]
                    active_turn = store.get_turn(tid)
                    active_audit = store.get_audit_for_turn(tid)

                if active_audit:
                    aid = str(active_audit["report"]["audit_id"])
                    f_count = len(active_audit["report"].get("findings") or [])
                    selected_finding = max(0, min(selected_finding, max(0, f_count - 1)))
                    for i in range(f_count):
                        if (aid, i) not in explanations:
                            cached = store.get_cached_explanation(aid, i)
                            if cached:
                                explanations[(aid, i)] = cached

                stdscr.erase()
                height, width = stdscr.getmaxyx()
                if height < 12 or width < 64:
                    _safe_addnstr(stdscr, 0, 0, "Resize terminal (>= 64x12). [q] quit", width - 1)
                    stdscr.refresh()
                else:
                    ctrl = read_control(options.state_dir)
                    st = daemon_status(options.state_dir)
                    paused = bool(ctrl.get("paused"))
                    alive = with_tail or st["alive"]
                    state_str = "■ STOPPED" if not alive else ("❚❚ PAUSED" if paused else "● RUNNING")
                    state_attr = curses.color_pair(1 if not alive else (2 if paused else 3))
                    backend_tag = get_backend(options.state_dir).upper()
                    c24 = triage_data["counts"]
                    header = (
                        f" POST-TURN AUDIT  {state_str}  mode:{backend_tag}  queue:{ctrl.get('queue_depth', 0)}   "
                        f"24h:{triage_data['total_24h']}  FAIL:{c24.get('fail', 0)}  WARN:{c24.get('warn', 0)}  "
                        f"PASS:{c24.get('pass', 0)}  avg:{triage_data['mean_score_24h']:+.1f} "
                    )
                    _safe_addnstr(stdscr, 0, 0, header, width - 1, state_attr | curses.A_BOLD)

                    # Tab bar
                    tab1_lbl = f" [1] TRIAGE 24h ({len(triage_data['items'])}) "
                    tab2_lbl = f" [2] TREE ({len(provider_tree)} providers) "
                    tab3_lbl = " [3] DASHBOARD "
                    _safe_addnstr(stdscr, 1, 1, tab1_lbl, len(tab1_lbl), (curses.A_REVERSE | curses.color_pair(4) | curses.A_BOLD) if active_tab == 1 else curses.A_DIM)
                    _safe_addnstr(stdscr, 1, 2 + len(tab1_lbl), tab2_lbl, len(tab2_lbl), (curses.A_REVERSE | curses.color_pair(4) | curses.A_BOLD) if active_tab == 2 else curses.A_DIM)
                    _safe_addnstr(stdscr, 1, 3 + len(tab1_lbl) + len(tab2_lbl), tab3_lbl, len(tab3_lbl), (curses.A_REVERSE | curses.color_pair(4) | curses.A_BOLD) if active_tab == 3 else curses.A_DIM)

                    if active_tab == 3:
                        _draw_dashboard(stdscr, dash_data, ctrl, height, width, style_map)
                        _safe_addnstr(stdscr, height - 3, 0, "─" * (width - 1), width - 1, curses.A_DIM)
                        status_msg = live_note["text"]
                        if not alive:
                            err = ctrl.get("last_error")
                            status_msg = f"Daemon stopped ({err[:60]}). Press [p] to start." if err else "Daemon stopped. Press [p] to start."
                        _safe_addnstr(stdscr, height - 2, 1, status_msg, width - 2, curses.color_pair(4))
                        shortcuts = " [1/2/3/Tab] Views  [p] Pause  [b] Local/API  [?] Help  [q] Quit"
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
                        elif ch == ord("1"):
                            active_tab = 1
                            focus_pane = "left"
                        elif ch == ord("2"):
                            active_tab = 2
                            focus_pane = "left"
                        elif ch == ord("3"):
                            active_tab = 3
                        elif ch == 9:
                            active_tab = 1
                            focus_pane = "left"
                        elif ch in (ord("p"), ord("P")):
                            new_paused = not bool(read_control(options.state_dir).get("paused"))
                            set_paused(new_paused, options.state_dir)
                            live_note["text"] = "Tail PAUSED." if new_paused else "Tail RUNNING."
                        elif ch in (ord("b"), ord("B")):
                            updated = toggle_backend(options.state_dir)
                            live_note["text"] = f"Judge backend switched to {updated['backend'].upper()}."
                        continue

                    left_w = max(36, min(50, width * 2 // 5))
                    right_x = left_w + 2
                    right_w = width - right_x - 1
                    body_top = 4
                    body_h = height - 7

                    _safe_addnstr(stdscr, 2, 0, "─" * left_w + "┬" + "─" * (width - left_w - 2), width - 1, curses.A_DIM)
                    left_title = "TRIAGE 24h" if active_tab == 1 else "TREE"
                    left_cue = f"▸ {left_title} [ACTIVE]" if focus_pane == "left" else f"  {left_title}"
                    right_cue = "▸ DETAILS [ACTIVE]" if focus_pane == "right" else "  DETAILS"
                    _safe_addnstr(
                        stdscr, 3, 1, left_cue.ljust(left_w - 2), left_w - 2,
                        (curses.color_pair(4) | curses.A_BOLD | curses.A_REVERSE) if focus_pane == "left" else curses.A_DIM,
                    )
                    _safe_addnstr(stdscr, 3, left_w, "│", 1, curses.color_pair(4) if focus_pane == "right" else curses.A_DIM)
                    _safe_addnstr(
                        stdscr, 3, right_x, right_cue.ljust(right_w), right_w,
                        (curses.color_pair(4) | curses.A_BOLD | curses.A_REVERSE) if focus_pane == "right" else curses.A_DIM,
                    )
                    for y in range(body_top, height - 3):
                        _safe_addnstr(stdscr, y, left_w, "│", 1, curses.color_pair(4) if focus_pane == "right" else curses.A_DIM)

                    # LEFT PANE
                    if active_tab == 1:
                        items = triage_data["items"]
                        if not items:
                            _safe_addnstr(stdscr, body_top + 1, 2, "✓ All clear in the last 24h!", left_w - 3, curses.color_pair(3) | curses.A_BOLD)
                            _safe_addnstr(stdscr, body_top + 3, 2, "Press [2] to browse full Tree.", left_w - 3, curses.A_DIM)
                        else:
                            slots = max(1, body_h // 2)
                            start_i = max(0, triage_idx - slots + 1)
                            for s_i, idx in enumerate(range(start_i, min(len(items), start_i + slots))):
                                it = items[idx]
                                y = body_top + s_i * 2
                                v = it["verdict"].upper()[:4]
                                rev = " ✓" if it["reviewed"] else ""
                                jtag = _judge_tag(it.get("judge_model", ""))
                                fb = fb_map.get(str(it["audit"]["audit_id"]), "")
                                fb_tag = f" [{fb.upper()}]" if fb else ""
                                tr_arrow = {"improving": "↗", "degrading": "↘", "stable": "→"}.get(str(it.get("trend", "stable")), "→")
                                ctag = _conf_tag(str(it.get("confidence", "")))
                                cnt_tag = f"{it.get('fail_count', 0)}F/{it.get('warn_count', 0)}W"
                                tags_str = " ".join(f"#{tg}" for tg in (it.get("top_tags") or [])[:2])
                                l1 = f" {v:4} {_src_tag(it['app_name'])}/{jtag} {it['score']:+4.1f}{tr_arrow} {ctag} {_short_time(it['captured_at'])} {cnt_tag}{rev}{fb_tag}"
                                l2 = f"   [{it['session_name'][:22]}] {tags_str}".rstrip()
                                is_sel = idx == triage_idx
                                attr1 = curses.A_REVERSE if is_sel else 0
                                attr1 |= curses.color_pair(1 if v == "FAIL" else 2) | curses.A_BOLD
                                _safe_addnstr(stdscr, y, 1, l1.ljust(left_w - 2), left_w - 2, attr1)
                                if y + 1 < height - 3:
                                    _safe_addnstr(stdscr, y + 1, 1, l2.ljust(left_w - 2), left_w - 2, curses.A_REVERSE if is_sel else curses.A_DIM)
                    else:
                        if not tree_rows:
                            _safe_addnstr(stdscr, body_top + 1, 2, "No sessions recorded yet.", left_w - 3, curses.A_DIM)
                        else:
                            start_i = max(0, tree_idx - body_h + 1)
                            for row_y, idx in enumerate(range(start_i, min(len(tree_rows), start_i + body_h))):
                                node = tree_rows[idx]
                                y = body_top + row_y
                                is_sel = idx == tree_idx
                                attr = curses.A_REVERSE if is_sel else 0
                                if node["kind"] == "provider":
                                    p = node["data"]
                                    arrow = "▾" if node["open"] else "▸"
                                    txt = f"{arrow} {p['provider']} ({p['turns_count']}t · {p['mean_score']:+.1f} · {p['fail_count']}F)"
                                    attr |= curses.color_pair(4) | curses.A_BOLD
                                elif node["kind"] == "session":
                                    s = node["data"]
                                    arrow = "▾" if node["open"] else "▸"
                                    tr_arrow = {"improving": "↗", "degrading": "↘", "stable": "→"}.get(str(s.get("trend", "stable")), "→")
                                    ctag = _conf_tag(str(s.get("last_confidence", "")))
                                    ts_short = _short_time(str(s.get("last_captured_at") or ""))
                                    txt = f"  {arrow} [{s['last_score']:+4.1f}{tr_arrow} {ctag}] {s['session_name'][:18]} ({s['turn_count']}t {ts_short})"
                                    attr |= curses.color_pair(1 if s["min_score"] < -4 else (2 if s["min_score"] < 0 else 3))
                                else:
                                    pt = node["data"]
                                    v = pt["verdict"].upper()[:4]
                                    ctag = _conf_tag(str(pt.get("confidence", "")))
                                    txt = f"      T{node['turn_num']:<2} {pt['score']:+5.1f} {ctag} {v:4} {pt['prompt_preview'][:18]}"
                                    if v == "FAIL":
                                        attr |= curses.color_pair(1)
                                    elif v == "WARN":
                                        attr |= curses.color_pair(2)
                                    elif v == "PASS":
                                        attr |= curses.color_pair(3)
                                _safe_addnstr(stdscr, y, 1, txt.ljust(left_w - 2), left_w - 2, attr)

                    # RIGHT PANE
                    detail_lines: list[tuple[str, str]] = []
                    if active_turn is not None:
                        with explaining_lock:
                            exp_key_now = explaining_state["key"]
                        detail_lines = _build_detail_lines(
                            active_turn,
                            active_audit,
                            right_w,
                            selected_finding=selected_finding,
                            show_passed=show_passed,
                            explanations=explanations,
                            explaining_key=exp_key_now,
                        )
                    elif active_tab == 2 and tree_rows:
                        node = tree_rows[tree_idx]
                        if node["kind"] == "provider":
                            p = node["data"]
                            detail_lines.append((f"PROVIDER: {p['provider']}", "info"))
                            detail_lines.append(("─" * min(right_w, 72), "dim"))
                            detail_lines.append(
                                (
                                    f"Sessions: {p['sessions_count']}  ·  Turns: {p['turns_count']}  ·  "
                                    f"Mean: {p['mean_score']:+.2f}  ·  FAIL: {p['fail_count']}  ·  WARN: {p['warn_count']}",
                                    "bold",
                                )
                            )
                            detail_lines.append(("", "normal"))
                            for s in p["sessions"][:10]:
                                st_style = "fail" if s["min_score"] < -4 else ("warn" if s["min_score"] < 0 else "pass")
                                detail_lines.append(
                                    (f"  [{s['mean_score']:+5.1f}] {s['session_name']}  ({s['turn_count']}t · delta {s['delta']:+.1f})", st_style)
                                )
                        elif node["kind"] == "session":
                            s = node["data"]
                            for ln in render_trajectory_chart(s):
                                st_style = "fail" if " -" in ln else ("pass" if " +" in ln else "info" if ln.startswith("Session") else "normal")
                                detail_lines.append((ln, st_style))
                            detail_lines.append(("", "normal"))
                            detail_lines.append(("Press [Enter] or [→] to expand turns in this session.", "dim"))

                    max_scroll = max(0, len(detail_lines) - body_h)
                    detail_scroll = max(0, min(detail_scroll, max_scroll))
                    for idx, (text, style) in enumerate(detail_lines[detail_scroll : detail_scroll + body_h]):
                        _safe_addnstr(stdscr, body_top + idx, right_x, text, right_w, style_map.get(style, 0))

                    _safe_addnstr(stdscr, height - 3, 0, "─" * left_w + "┴" + "─" * (width - left_w - 2), width - 1, curses.A_DIM)
                    status_msg = live_note["text"]
                    if not alive:
                        err = ctrl.get("last_error")
                        status_msg = f"Daemon stopped ({err[:60]}). Press [p] to start." if err else "Daemon stopped. Press [p] to start."
                    _safe_addnstr(stdscr, height - 2, 1, status_msg, width - 2, curses.color_pair(4))
                    shortcuts = (
                        " [1/2/3/Tab] Views  [↑/↓] Move  [←/→] Tree/Pane  [e] Explain  "
                        "[f/t] FP/TP  [a] Abstain  [v] Passed  [p] Pause  [b] Local/API  [?] Help  [q] Quit"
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
                elif ch == ord("1"):
                    active_tab = 1
                    focus_pane = "left"
                    detail_scroll = 0
                elif ch == ord("2"):
                    active_tab = 2
                    focus_pane = "left"
                    detail_scroll = 0
                elif ch == ord("3"):
                    active_tab = 3
                    focus_pane = "left"
                    detail_scroll = 0
                elif ch == 9:  # Tab
                    active_tab = (active_tab % 3) + 1
                    focus_pane = "left"
                    detail_scroll = 0
                elif ch in (ord("p"), ord("P")):
                    st_now = daemon_status(options.state_dir)
                    if not with_tail and not st_now["alive"]:
                        set_paused(False, options.state_dir)
                        ensure_bin = shutil.which("postturn-audit-ensure-daemon")
                        if ensure_bin:
                            subprocess.Popen([ensure_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            live_note["text"] = "Starting background daemon..."
                    else:
                        new_paused = not bool(read_control(options.state_dir).get("paused"))
                        set_paused(new_paused, options.state_dir)
                        live_note["text"] = "Tail PAUSED." if new_paused else "Tail RUNNING."
                elif ch in (ord("b"), ord("B")):
                    updated = toggle_backend(options.state_dir)
                    live_note["text"] = f"Judge backend switched to {str(updated.get('backend', 'local')).upper()}."
                elif ch in (ord("v"), ord("V")):
                    show_passed = not show_passed
                elif ch in (ord("r"), ord("R")):
                    last_reload = 0.0
                    live_note["text"] = "Refreshed."
                elif ch in (ord("j"), curses.KEY_DOWN):
                    if focus_pane == "right":
                        f_count = len(active_audit["report"].get("findings") or []) if active_audit else 0
                        if f_count and selected_finding < f_count - 1:
                            selected_finding += 1
                        else:
                            detail_scroll += 3
                    elif active_tab == 1 and triage_data["items"]:
                        triage_idx = min(len(triage_data["items"]) - 1, triage_idx + 1)
                        selected_finding = 0
                        detail_scroll = 0
                    elif active_tab == 2 and tree_rows:
                        tree_idx = min(len(tree_rows) - 1, tree_idx + 1)
                        selected_finding = 0
                        detail_scroll = 0
                elif ch in (ord("k"), curses.KEY_UP):
                    if focus_pane == "right":
                        if detail_scroll > 0 and selected_finding == 0:
                            detail_scroll = max(0, detail_scroll - 3)
                        elif selected_finding > 0:
                            selected_finding -= 1
                        else:
                            detail_scroll = max(0, detail_scroll - 3)
                    elif active_tab == 1 and triage_data["items"]:
                        triage_idx = max(0, triage_idx - 1)
                        selected_finding = 0
                        detail_scroll = 0
                    elif active_tab == 2 and tree_rows:
                        tree_idx = max(0, tree_idx - 1)
                        selected_finding = 0
                        detail_scroll = 0
                elif ch in (curses.KEY_RIGHT, ord("l")):
                    if active_tab == 2 and tree_rows:
                        node = tree_rows[tree_idx]
                        if node["kind"] == "provider":
                            expanded_providers.add(node["id"])
                            tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions)
                        elif node["kind"] == "session":
                            expanded_sessions.add(node["id"])
                            tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions)
                        else:
                            focus_pane = "right"
                    else:
                        focus_pane = "right"
                elif ch in (curses.KEY_LEFT, ord("h")):
                    if focus_pane == "right":
                        focus_pane = "left"
                    elif active_tab == 2 and tree_rows:
                        node = tree_rows[tree_idx]
                        if node["kind"] == "provider":
                            expanded_providers.discard(node["id"])
                            tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions)
                        elif node["kind"] == "session":
                            expanded_sessions.discard(node["id"])
                            tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions)
                elif ch in (ord(" "), curses.KEY_ENTER, 10, 13):
                    if active_tab == 2 and tree_rows and tree_rows[tree_idx]["kind"] in ("provider", "session"):
                        node = tree_rows[tree_idx]
                        target_set = expanded_providers if node["kind"] == "provider" else expanded_sessions
                        if node["id"] in target_set:
                            target_set.discard(node["id"])
                        else:
                            target_set.add(node["id"])
                        tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions)
                    elif active_turn and active_audit and (active_audit["report"].get("findings") or []):
                        aid = str(active_audit["report"]["audit_id"])
                        if (aid, selected_finding) not in explanations:
                            live_note["text"] = f"Generating explanation for finding #{selected_finding + 1}..."
                            _trigger_explain(active_turn, active_audit, selected_finding)
                elif ch in (ord("e"), ord("E")):
                    if active_turn and active_audit and (active_audit["report"].get("findings") or []):
                        aid = str(active_audit["report"]["audit_id"])
                        if (aid, selected_finding) in explanations:
                            live_note["text"] = "Explanation already loaded."
                        else:
                            live_note["text"] = f"Generating explanation for finding #{selected_finding + 1}..."
                            _trigger_explain(active_turn, active_audit, selected_finding)
                elif ch == ord("]") and active_audit:
                    f_count = len(active_audit["report"].get("findings") or [])
                    if f_count:
                        selected_finding = (selected_finding + 1) % f_count
                elif ch == ord("[") and active_audit:
                    f_count = len(active_audit["report"].get("findings") or [])
                    if f_count:
                        selected_finding = (selected_finding - 1) % f_count
                elif ch in (ord("J"), curses.KEY_NPAGE):
                    detail_scroll += 5
                elif ch in (ord("K"), curses.KEY_PPAGE):
                    detail_scroll = max(0, detail_scroll - 5)
                elif ch in (ord("c"), ord("C")) and active_audit:
                    ok = _copy_to_clipboard(format_copy_for_chat(active_audit["report"]))
                    live_note["text"] = "Review text copied to clipboard." if ok else "Clipboard copy failed."
                elif ch in (ord("m"), ord("M")) and active_audit:
                    store.append_event(
                        "human_reviewed",
                        str(active_audit["report"]["turn_id"]),
                        {"audit_id": str(active_audit["report"]["audit_id"])},
                    )
                    last_reload = 0.0
                    live_note["text"] = f"Marked reviewed: {active_audit['report']['audit_id']}"
                elif ch in (ord("a"), ord("A")):
                    hide_abstain = not hide_abstain
                    tree_rows = _flatten_tree(provider_tree, expanded_providers, expanded_sessions, hide_abstain=hide_abstain)
                    tree_idx = max(0, min(tree_idx, max(0, len(tree_rows) - 1)))
                    live_note["text"] = "Abstain turns hidden." if hide_abstain else "Abstain turns visible."
                elif ch in (ord("f"), ord("F")) and active_audit:
                    aid = str(active_audit["report"]["audit_id"])
                    new_lbl = "clear" if fb_map.get(aid) == "fp" else "fp"
                    store.record_feedback(aid, new_lbl)
                    pol = recompute_learned_policy(store)
                    last_reload = 0.0
                    live_note["text"] = (
                        f"Marked {aid} as [FP] · policy auto-updated ({pol['total_feedback']} labels)"
                        if new_lbl == "fp"
                        else f"Cleared feedback on {aid}"
                    )
                elif ch in (ord("t"), ord("T")) and active_audit:
                    aid = str(active_audit["report"]["audit_id"])
                    new_lbl = "clear" if fb_map.get(aid) == "tp" else "tp"
                    store.record_feedback(aid, new_lbl)
                    pol = recompute_learned_policy(store)
                    last_reload = 0.0
                    live_note["text"] = (
                        f"Marked {aid} as [TP] · policy auto-updated ({pol['total_feedback']} labels)"
                        if new_lbl == "tp"
                        else f"Cleared feedback on {aid}"
                    )
        return 0

    try:
        locale.setlocale(locale.LC_ALL, "")
        return curses.wrapper(_ui)
    finally:
        stop_event.set()
        if worker is not None:
            worker.join(timeout=2.0)
