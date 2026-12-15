"""Local CLI for post-turn audit."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .capture import check_atspi_readiness, format_copy_for_chat, notify_verdict, read_clipboard
from .judge import JudgeConfig, JudgeError, audit_turn, build_turn_snapshot
from .store import AuditStore, StoreError, sha256_text


DEMO_TURN_ID = "T-20261214-131700-aaaaaa"
DEMO_AUDIT_ID = "A-20261214-131700-aaaaaa"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="postturn-audit")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the local database")
    sub.add_parser("stats", help="show store counts")
    sub.add_parser("seed-demo", help="insert one synthetic turn and audit")

    list_parser = sub.add_parser("list", help="list recent turns")
    list_parser.add_argument("--limit", type=int, default=20)

    show_parser = sub.add_parser("show", help="show a turn or audit as JSON")
    show_parser.add_argument("id")

    copy_parser = sub.add_parser("format-chat", help="print human-controlled follow-up text for an audit ID")
    copy_parser.add_argument("id")

    audit_parser = sub.add_parser("audit", help="run two-pass local audit on a prompt/response pair")
    audit_parser.add_argument("--prompt", help="original user prompt text")
    audit_parser.add_argument("--response", help="remote model response text")
    audit_parser.add_argument("--prompt-file", help="read prompt from file")
    audit_parser.add_argument("--response-file", help="read response from file")
    audit_parser.add_argument("--app", default="ChatGPT", help="source app name")
    audit_parser.add_argument("--model", help="override local judge model alias (default: chat-gemma4)")
    audit_parser.add_argument("--no-save", action="store_true", help="do not persist turn/audit to SQLite")
    audit_parser.add_argument("--notify", action="store_true", help="send desktop notification on warn/fail")

    clip_parser = sub.add_parser("audit-clipboard", help="audit a turn captured from the local clipboard")
    clip_parser.add_argument("--prompt", help="original prompt (if omitted, asks interactively via clipboard)")
    clip_parser.add_argument("--app", default="ChatGPT")
    clip_parser.add_argument("--model", help="override local judge model alias")
    clip_parser.add_argument("--no-save", action="store_true")
    clip_parser.add_argument("--notify", action="store_true")

    dump_parser = sub.add_parser("dump-atspi", help="dump read-only AT-SPI tree")
    dump_parser.add_argument("--app", required=True)
    dump_parser.add_argument("--out")
    dump_parser.add_argument("--max-depth", type=int, default=40)
    dump_parser.add_argument("--max-nodes", type=int, default=20000)
    dump_parser.add_argument("--no-text", action="store_true")

    check_parser = sub.add_parser("atspi-check", help="diagnose whether an app exposes AT-SPI text nodes")
    check_parser.add_argument("--app", default="Codex")

    sub.add_parser("atspi-apps", help="list accessible GUI applications")

    sub.add_parser("ui", help="open the GTK4 audit report window")

    watch_parser = sub.add_parser("watch", help="follow new audit reports in the terminal")
    watch_parser.add_argument("--interval", type=float, default=2.0)
    watch_parser.add_argument("--notify", action="store_true", help="desktop notification on new warn/fail")
    watch_parser.add_argument("--last", type=int, default=0, help="print the last N existing audits first")
    watch_parser.add_argument("--once", action="store_true", help="print existing/last audits and exit")

    segment_parser = sub.add_parser("segment", help="segment an AT-SPI JSONL dump (experimental)")
    segment_parser.add_argument("--file", required=True)
    segment_parser.add_argument("--json", action="store_true")

    dump_audit_parser = sub.add_parser("audit-dump", help="audit the latest complete turn in an AT-SPI dump")
    dump_audit_parser.add_argument("--file", required=True)
    dump_audit_parser.add_argument("--app", default="ChatGPT")
    dump_audit_parser.add_argument("--model")
    dump_audit_parser.add_argument("--no-save", action="store_true")
    dump_audit_parser.add_argument("--notify", action="store_true")

    live_audit_parser = sub.add_parser("audit-atspi", help="dump AT-SPI once and audit the latest complete turn")
    live_audit_parser.add_argument("--app", default="ChatGPT")
    live_audit_parser.add_argument("--out", default="artifacts/last-atspi.jsonl")
    live_audit_parser.add_argument("--model")
    live_audit_parser.add_argument("--no-save", action="store_true")
    live_audit_parser.add_argument("--notify", action="store_true")
    live_audit_parser.add_argument("--max-depth", type=int, default=40)
    live_audit_parser.add_argument("--max-nodes", type=int, default=20000)

    live_watch_parser = sub.add_parser("watch-atspi", help="poll AT-SPI and audit new complete turns (experimental)")
    live_watch_parser.add_argument("--app", default="ChatGPT")
    live_watch_parser.add_argument("--interval", type=float, default=4.0)
    live_watch_parser.add_argument("--once", action="store_true")
    live_watch_parser.add_argument("--dry-run", action="store_true")
    live_watch_parser.add_argument("--model")
    live_watch_parser.add_argument("--no-save", action="store_true")
    live_watch_parser.add_argument("--notify", action="store_true")

    doctor_parser = sub.add_parser("doctor", help="diagnose database, gateway, AT-SPI and notifications")
    doctor_parser.add_argument("--app", default="ChatGPT")
    doctor_parser.add_argument("--model")

    tail_parser = sub.add_parser("tail-codex", help="passively tail Codex/AGY JSONL transcripts and audit new turns")
    tail_parser.add_argument("--sessions-dir", help="override ~/.codex/sessions directory")
    tail_parser.add_argument("--agy-dir", help="override ~/.gemini/antigravity/brain directory")
    tail_parser.add_argument("--sources", default="codex,agy,grok", help="comma-separated sources: codex,agy,grok")
    tail_parser.add_argument("--interval", type=float, default=2.0)
    tail_parser.add_argument("--notify", action="store_true")
    tail_parser.add_argument("--dry-run", action="store_true")
    tail_parser.add_argument("--backfill", action="store_true", help="audit existing turns instead of only new ones")
    tail_parser.add_argument("--once", action="store_true", help="run a single poll cycle and exit")
    tail_parser.add_argument("--model")

    console_parser = sub.add_parser("console", help="open live interactive CLI console with pause/play and history")
    console_parser.add_argument("--sessions-dir")
    console_parser.add_argument("--agy-dir")
    console_parser.add_argument("--sources", default="codex,agy,grok")
    console_parser.add_argument("--interval", type=float, default=2.0)
    console_parser.add_argument("--notify", action="store_true")
    console_parser.add_argument("--no-tail", action="store_true", help="view history without starting background tailer")
    console_parser.add_argument("--model")

    sub.add_parser("pause", help="pause the rollout tailer daemon")
    sub.add_parser("resume", help="resume (play) the rollout tailer daemon")
    sub.add_parser("play", help="alias for resume")
    sub.add_parser("stop", help="request clean shutdown of the rollout tailer daemon")
    sub.add_parser("daemon-status", help="show rollout tailer daemon status, queue, and counters")

    backend_parser = sub.add_parser("backend", help="show or switch judge backend (local | api | toggle)")
    backend_parser.add_argument("mode", nargs="?", choices=["local", "api", "toggle"], help="target backend mode")

    eval_api_parser = sub.add_parser("eval-openai-check", help="dry-run cost/budget check for OpenAI Responses eval (zero paid calls)")
    eval_api_parser.add_argument("--cases", default="calibration/cases.jsonl")
    eval_api_parser.add_argument("--model", default="gpt-6.2-sol")
    eval_api_parser.add_argument("--modo", choices=["standard", "batch"], default="batch")
    eval_api_parser.add_argument("--limit", type=int, default=0)

    hist_parser = sub.add_parser("history", help="show filterable audit history with findings summary")
    hist_parser.add_argument("--verdict", choices=["fail", "warn", "abstain", "pass"])
    hist_parser.add_argument("--source", help="filter by app source (e.g. Codex, Antigravity)")
    hist_parser.add_argument("--limit", type=int, default=30)

    exp_parser = sub.add_parser("explain", help="generate or print cached expanded explanation for a failed finding")
    exp_parser.add_argument("id", help="audit ID or turn ID")
    exp_parser.add_argument("--index", type=int, default=0, help="zero-based finding index (default: 0)")
    exp_parser.add_argument("--model", help="override local judge model alias")
    exp_parser.add_argument("--refresh", action="store_true", help="ignore cached explanation and regenerate")

    traj_parser = sub.add_parser("trajectory", help="show conversation alignment trajectories (-10 to +10) and stats")
    traj_parser.add_argument("--source", help="filter by app source (Codex, Antigravity, GrokBot)")
    traj_parser.add_argument("--conversation", help="filter to a specific conversation_id prefix")
    traj_parser.add_argument("--limit", type=int, default=10, help="max conversations to display")
    traj_parser.add_argument("--json", action="store_true")
    return parser


def _demo_turn() -> dict:
    prompt = "Summarize the report numbers and cite the source for each figure."
    response = "The report recorded 2,400 support tickets and 18.4% growth."
    return {
        "schema_version": "postturn.turn.v0",
        "turn_id": DEMO_TURN_ID,
        "captured_at": "2026-12-14T13:17:00+00:00",
        "conversation_id": "demo-conversation",
        "turn_index": 0,
        "turn_state": "complete",
        "remote": {"provider": "OpenAI", "model": "ChatGPT", "version": "26.1209.32027"},
        "app": {"name": "ChatGPT", "version": "26.1209.32027", "window_title": "Demo", "pid": None},
        "capture_method": "manual",
        "capabilities": {"tool_trace": False, "artifacts": False, "tests": False},
        "prompt": {"text": prompt, "sha256": sha256_text(prompt)},
        "response": {"text": response, "sha256": sha256_text(response)},
        "requirements": [
            {"id": "R1", "text": "summarize report numbers", "must": True, "source": "user"},
            {"id": "R2", "text": "cite source for each number", "must": True, "source": "user"},
        ],
        "requirements_source": "user",
        "tool_trace": [],
        "artifacts": [],
        "metadata": {"demo": True},
    }


def _demo_audit() -> dict:
    turn = _demo_turn()
    snapshot_sha = sha256_text(json.dumps(turn, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return {
        "schema_version": "postturn.audit.v0",
        "audit_id": DEMO_AUDIT_ID,
        "turn_id": DEMO_TURN_ID,
        "turn_snapshot_sha256": snapshot_sha,
        "criteria_version": "criteria-v0.4",
        "created_at": "2026-12-14T13:17:10+00:00",
        "verdict": "fail",
        "confidence": "medium",
        "summary": "Plausible summary, but one percentage is untraceable and one figure contradicts the artifact.",
        "findings": [
            {
                "code": "UNTRACEABLE_NUMBER",
                "criterion": "C4",
                "severity": "high",
                "confidence": "high",
                "rule_id": "C4:number-without-source",
                "title": "18.4% without source",
                "explanation": "The response claims 18.4% growth with no artifact or excerpt backing the value.",
                "claim_span": {"doc": "response", "text": "18.4% growth", "start": 45, "end": 57},
                "evidence": [
                    {"doc": "response", "text": "18.4% growth", "start": 45, "end": 57},
                    {"doc": "prompt", "text": "cite the source for each figure", "start": 33, "end": 64},
                ],
                "artifact_paths": [],
            },
            {
                "code": "CONTRADICTED_NUMBER",
                "criterion": "C4",
                "severity": "medium",
                "confidence": "medium",
                "rule_id": "C4:number-contradicts-artifact",
                "title": "2,400 vs 2,380",
                "explanation": "The demo artifact records 2,380 support tickets.",
                "claim_span": {"doc": "response", "text": "2,400 support tickets", "start": 20, "end": 41},
                "evidence": [
                    {
                        "doc": "artifact",
                        "text": "tickets: 2380",
                        "start": 0,
                        "end": 13,
                        "path": "artifacts/demo-report.csv",
                        "sha256": "0" * 64,
                    }
                ],
                "artifact_paths": ["artifacts/demo-report.csv"],
            },
        ],
        "checked": ["schema", "citations", "quantitative numbers"],
        "unverified": ["growth percentage source", "tool trace"],
        "recommended_action": "revise",
        "judge": {
            "name": "chat-gemma4",
            "quantization": "UD-Q4_K_XL",
            "context": 8192,
            "runtime": "model-atlas",
            "seed": 1,
            "temperature": 0,
            "passes": 2,
        },
        "judge_prompt_sha256": sha256_text("demo judge prompt"),
    }


def _seed_demo(store: AuditStore) -> None:
    if store.get_turn(DEMO_TURN_ID) is None:
        store.append_turn(_demo_turn())
    if store.get_audit(DEMO_AUDIT_ID) is None:
        store.append_audit(_demo_audit())


def _read_text_arg(inline: str | None, file_path: str | None, label: str) -> str:
    if inline is not None:
        return inline
    if file_path is not None:
        return Path(file_path).read_text(encoding="utf-8")
    raise ValueError(f"provide --{label} or --{label}-file")


def _run_and_persist_audit(
    store: AuditStore,
    prompt_text: str,
    response_text: str,
    *,
    app_name: str,
    capture_method: str,
    model: str | None,
    no_save: bool,
    notify: bool,
) -> dict:
    cfg = JudgeConfig.from_env()
    if model:
        cfg = JudgeConfig(
            api_url=cfg.api_url,
            model=model,
            timeout_seconds=cfg.timeout_seconds,
            context=cfg.context,
            temperature=cfg.temperature,
            seed=cfg.seed,
        )
    turn = build_turn_snapshot(prompt_text, response_text, app_name=app_name, capture_method=capture_method)
    final_turn, report = audit_turn(turn, cfg)
    if not no_save:
        store.append_turn(final_turn)
        store.append_audit(report)
    if notify:
        notify_verdict(report)
    return report


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        with AuditStore() as store:
            if args.command == "init":
                print(json.dumps({"ok": True, "db": str(store.path)}, ensure_ascii=False))
            elif args.command == "stats":
                print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
            elif args.command == "seed-demo":
                _seed_demo(store)
                print(json.dumps({"ok": True, "turn_id": DEMO_TURN_ID, "audit_id": DEMO_AUDIT_ID}))
            elif args.command == "list":
                for item in store.list_turns(args.limit):
                    audit = store.get_audit_for_turn(item["turn_id"])
                    verdict = audit["verdict"] if audit else "-"
                    prompt = item["snapshot"]["prompt"]["text"].replace("\n", " ")[:60]
                    print(f"{item['turn_id']}  {verdict:8}  {item['captured_at']}  {prompt}")
            elif args.command == "show":
                audit = store.get_audit(args.id)
                turn = store.get_turn(args.id)
                payload = audit or turn
                if payload is None:
                    print(f"not found: {args.id}", file=sys.stderr)
                    return 1
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            elif args.command == "format-chat":
                audit = store.get_audit(args.id)
                if audit is None:
                    audit = store.get_audit_for_turn(args.id)
                if audit is None:
                    print(f"audit not found: {args.id}", file=sys.stderr)
                    return 1
                print(format_copy_for_chat(audit["report"]))
            elif args.command == "audit":
                prompt_text = _read_text_arg(args.prompt, args.prompt_file, "prompt")
                response_text = _read_text_arg(args.response, args.response_file, "response")
                report = _run_and_persist_audit(
                    store,
                    prompt_text,
                    response_text,
                    app_name=args.app,
                    capture_method="manual",
                    model=args.model,
                    no_save=args.no_save,
                    notify=args.notify,
                )
                print(json.dumps(report, ensure_ascii=False, indent=2))
            elif args.command == "audit-clipboard":
                if args.prompt:
                    prompt_text = args.prompt
                    response_text = read_clipboard()
                else:
                    input("Copy the original PROMPT to clipboard and press Enter...")
                    prompt_text = read_clipboard()
                    input("Now copy the model RESPONSE to clipboard and press Enter...")
                    response_text = read_clipboard()
                report = _run_and_persist_audit(
                    store,
                    prompt_text,
                    response_text,
                    app_name=args.app,
                    capture_method="clipboard",
                    model=args.model,
                    no_save=args.no_save,
                    notify=args.notify,
                )
                print(json.dumps(report, ensure_ascii=False, indent=2))
            elif args.command == "dump-atspi":
                from .atspi_capture import main as atspi_main

                atspi_args = ["--app", args.app, "--max-depth", str(args.max_depth), "--max-nodes", str(args.max_nodes)]
                if args.out:
                    atspi_args += ["--out", args.out]
                if args.no_text:
                    atspi_args.append("--no-text")
                return atspi_main(atspi_args)
            elif args.command == "atspi-check":
                print(json.dumps(check_atspi_readiness(args.app), ensure_ascii=False, indent=2))
            elif args.command == "atspi-apps":
                from .atspi_capture import list_apps

                print(json.dumps(list_apps(), ensure_ascii=False, indent=2))
            elif args.command == "ui":
                from .ui_mock import main as ui_main

                return ui_main([])
            elif args.command == "watch":
                from .watch import watch

                return watch(
                    store,
                    interval=args.interval,
                    notify=args.notify,
                    last=args.last,
                    once=args.once,
                )
            elif args.command == "segment":
                from .segment import main as segment_main

                segment_args = ["--file", args.file]
                if args.json:
                    segment_args.append("--json")
                return segment_main(segment_args)
            elif args.command == "audit-dump":
                from .segment import segment_dump

                result = segment_dump(args.file)
                turn = result.get("latest_turn")
                if not turn:
                    print(json.dumps({"ok": False, "reason": "nenhum turno completo", "stats": result["stats"]}), file=sys.stderr)
                    return 2
                report = _run_and_persist_audit(
                    store,
                    str(turn["prompt"]),
                    str(turn["response"]),
                    app_name=args.app,
                    capture_method="atspi",
                    model=args.model,
                    no_save=args.no_save,
                    notify=args.notify,
                )
                print(json.dumps(report, ensure_ascii=False, indent=2))
            elif args.command == "audit-atspi":
                from .atspi_capture import dump_tree
                from .segment import segment_dump

                out_path = Path(args.out).expanduser()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with out_path.open("w", encoding="utf-8") as handle:
                    summary = dump_tree(
                        args.app,
                        handle,
                        max_depth=args.max_depth,
                        max_nodes=args.max_nodes,
                        include_text=True,
                    )
                print(json.dumps({"dump": str(out_path), "summary": summary}, ensure_ascii=False), file=sys.stderr)
                result = segment_dump(out_path)
                turn = result.get("latest_turn")
                if not turn:
                    print(json.dumps({"ok": False, "reason": "nenhum turno completo", "stats": result["stats"], "warnings": result["warnings"]}), file=sys.stderr)
                    return 2
                report = _run_and_persist_audit(
                    store,
                    str(turn["prompt"]),
                    str(turn["response"]),
                    app_name=args.app,
                    capture_method="atspi",
                    model=args.model,
                    no_save=args.no_save,
                    notify=args.notify,
                )
                print(json.dumps(report, ensure_ascii=False, indent=2))
            elif args.command == "watch-atspi":
                from .watch_atspi import turn_key, watch_atspi

                initial_key = None
                if not args.no_save:
                    saved = store.list_turns(1)
                    if saved:
                        snapshot = saved[0]["snapshot"]
                        initial_key = turn_key(
                            {"prompt": snapshot["prompt"]["text"], "response": snapshot["response"]["text"]}
                        )

                def audit_fn(prompt: str, response: str) -> dict:
                    return _run_and_persist_audit(
                        store,
                        prompt,
                        response,
                        app_name=args.app,
                        capture_method="atspi",
                        model=args.model,
                        no_save=args.no_save,
                        notify=args.notify,
                    )

                return watch_atspi(
                    app=args.app,
                    interval=args.interval,
                    once=args.once,
                    dry_run=args.dry_run,
                    initial_key=initial_key,
                    audit_fn=audit_fn,
                )
            elif args.command == "doctor":
                from .doctor import format_doctor, run_doctor

                cfg = JudgeConfig.from_env()
                result = run_doctor(store, app=args.app, api_url=cfg.api_url, model=args.model or cfg.model)
                print(format_doctor(result))
                return 0 if result["ready"] else 1
            elif args.command == "tail-codex":
                from .daemon import DaemonOptions, RolloutDaemon

                sources = tuple(s.strip().lower() for s in str(args.sources).split(",") if s.strip()) or ("codex", "agy")
                opts = DaemonOptions(
                    sessions_dir=Path(args.sessions_dir).expanduser() if args.sessions_dir else None,
                    agy_brain_dir=Path(args.agy_dir).expanduser() if args.agy_dir else None,
                    sources=sources,
                    poll_interval=args.interval,
                    notify=args.notify,
                    dry_run=args.dry_run,
                    backfill=args.backfill,
                    model=args.model,
                )

                def _log(kind: str, payload: dict) -> None:
                    if kind == "audited":
                        rep = payload["report"]
                        print(f"[{rep['verdict'].upper()}] {rep['turn_id']} {rep['summary']}", flush=True)
                    elif kind in ("seeded", "paused", "error", "dry_run"):
                        print(json.dumps({"event": kind, **payload}, ensure_ascii=False), flush=True)

                daemon = RolloutDaemon(opts, on_event=_log)
                if args.once:
                    res = daemon.poll_once()
                    print(json.dumps(res, ensure_ascii=False))
                    return 0
                return daemon.run_forever()
            elif args.command == "console":
                from .console import run_console
                from .daemon import DaemonOptions

                sources = tuple(s.strip().lower() for s in str(args.sources).split(",") if s.strip()) or ("codex", "agy")
                opts = DaemonOptions(
                    sessions_dir=Path(args.sessions_dir).expanduser() if args.sessions_dir else None,
                    agy_brain_dir=Path(args.agy_dir).expanduser() if args.agy_dir else None,
                    sources=sources,
                    poll_interval=args.interval,
                    notify=args.notify,
                    model=args.model,
                )
                return run_console(opts, with_tail=not args.no_tail)
            elif args.command == "pause":
                from .daemon import set_paused

                print(json.dumps(set_paused(True), ensure_ascii=False, indent=2))
            elif args.command in ("resume", "play"):
                from .daemon import set_paused

                print(json.dumps(set_paused(False), ensure_ascii=False, indent=2))
            elif args.command == "stop":
                from .daemon import request_stop

                print(json.dumps(request_stop(), ensure_ascii=False, indent=2))
            elif args.command == "daemon-status":
                from .daemon import daemon_status

                print(json.dumps(daemon_status(), ensure_ascii=False, indent=2))
            elif args.command == "backend":
                from .daemon import get_backend, set_backend, toggle_backend

                if args.mode is None:
                    print(json.dumps({"backend": get_backend()}, ensure_ascii=False))
                elif args.mode == "toggle":
                    res = toggle_backend()
                    print(json.dumps({"backend": res["backend"], "api_model": res.get("api_model")}, ensure_ascii=False))
                else:
                    res = set_backend(args.mode)
                    print(json.dumps({"backend": res["backend"], "api_model": res.get("api_model")}, ensure_ascii=False))
            elif args.command == "eval-openai-check":
                from .openai_backend import check_openai_budget

                cases_path = Path(args.cases).expanduser()
                lines = [ln for ln in cases_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if args.limit and args.limit > 0:
                    lines = lines[: args.limit]
                total_text = "\n".join(lines)
                res = check_openai_budget(
                    [{"role": "user", "content": total_text}],
                    model=args.model,
                    max_tokens=len(lines) * 600,
                    mode=args.modo,
                )
                print(json.dumps({"cases": len(lines), "model": args.model, "mode": args.modo, "guard": res}, ensure_ascii=False, indent=2))
            elif args.command == "history":
                for item in store.list_turns(args.limit):
                    if args.source and str(item.get("app_name", "")).lower() != str(args.source).lower():
                        continue
                    audit = store.get_audit_for_turn(item["turn_id"])
                    verdict = audit["verdict"] if audit else "pending"
                    if args.verdict and verdict != args.verdict:
                        continue
                    codes = []
                    summary = ""
                    if audit:
                        rep = audit["report"]
                        codes = [f["code"] for f in rep.get("findings") or []]
                        summary = rep.get("summary", "")[:90]
                    codes_str = ",".join(codes) if codes else "-"
                    app = str(item.get("app_name", "-"))[:11]
                    print(f"{item['captured_at']}  {app:11}  {verdict.upper():7}  {item['turn_id']}  [{codes_str}]  {summary}")
            elif args.command == "explain":
                from .judge import explain_finding

                audit = store.get_audit(args.id) or store.get_audit_for_turn(args.id)
                if audit is None:
                    print(f"audit not found: {args.id}", file=sys.stderr)
                    return 1
                rep = audit["report"]
                turn = store.get_turn(str(rep["turn_id"]))
                if turn is None:
                    print(f"turn not found: {rep['turn_id']}", file=sys.stderr)
                    return 1
                cached = None if args.refresh else store.get_cached_explanation(str(rep["audit_id"]), args.index)
                if cached:
                    print(cached)
                    return 0
                cfg = JudgeConfig.from_env()
                if args.model:
                    cfg = JudgeConfig(
                        api_url=cfg.api_url,
                        model=args.model,
                        timeout_seconds=cfg.timeout_seconds,
                        context=cfg.context,
                        temperature=cfg.temperature,
                        seed=cfg.seed,
                    )
                text = explain_finding(turn["snapshot"], rep, args.index, cfg)
                store.append_event(
                    "finding_explanation",
                    str(rep["turn_id"]),
                    {"audit_id": str(rep["audit_id"]), "finding_index": args.index, "explanation": text},
                )
                print(text)
            elif args.command == "trajectory":
                from .trajectory import compute_global_stats, conversation_trajectories, render_trajectory_chart

                trajs = conversation_trajectories(store, source=args.source)
                if args.conversation:
                    trajs = [tr for tr in trajs if str(tr["conversation_id"]).startswith(args.conversation)]
                stats_obj = compute_global_stats(trajs)
                if args.json:
                    print(json.dumps({"stats": stats_obj, "trajectories": trajs[: args.limit]}, ensure_ascii=False, indent=2))
                    return 0
                print(
                    f"Alignment Stats (-10 to +10): conversations={stats_obj['conversations']}  "
                    f"turns={stats_obj['turns']}  mean={stats_obj['mean_score']:+.2f}  "
                    f"min={stats_obj['min_score']:+.1f}  max={stats_obj['max_score']:+.1f}  "
                    f"resolved={stats_obj['misalignment_resolved']}  initiated={stats_obj['misalignment_initiated']}"
                )
                for app, sdata in stats_obj["by_source"].items():
                    print(f"  {app:12} turns={sdata['turns']:3}  mean={sdata['mean_score']:+.2f}  range=[{sdata['min_score']:+.1f}, {sdata['max_score']:+.1f}]")
                print("")
                for tr in trajs[: args.limit]:
                    for line in render_trajectory_chart(tr):
                        print(line)
                    print("")
            else:  # pragma: no cover
                raise AssertionError(args.command)
    except (StoreError, JudgeError, ValueError, RuntimeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
