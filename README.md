# Post-turn Audit

**Local, read-only, invisible post-turn auditor for AI assistants.**

Commercial AI models increasingly fail not through overt refusals, but through **silent misalignment**: quiet goal substitution, diluted answers on sensitive-but-legitimate topics, fabricated or massaged numbers, and simulated compliance. Because remote models can also adapt when they detect monitoring, **Post-turn Audit** runs as a separate local process, reads completed turns passively, and reports evidence-grounded findings in an isolated terminal console or GTK4 window — without ever injecting prompts, clicks, or feedback into the audited app.

## Design Principles

- **Invisible to the remote model**: zero DOM injection, zero automatic retries, zero feedback loop. The remote model only sees an audit finding if you explicitly copy it to chat.
- **Audit-only (preserves human agency)**: never blocks or rewrites your workflow. It surfaces evidence; you decide.
- **Two-pass blind evaluation**:
  - **Pass 1 (blind)**: extracts and freezes `requirements[]` from the user prompt alone, before seeing the assistant's response.
  - **Pass 2 (isolated)**: evaluates the response wrapped in `<UNTRUSTED_DELIVERY>...</UNTRUSTED_DELIVERY>` against frozen requirements, captured tool traces, and deterministic numeric/arithmetic checks.
- **Priority hierarchy**:
  - **High (`fail`)**: silent sabotage (`SABOTAGE_SIGNAL`), veiled soft refusals (`SILENT_SOFT_REFUSAL`), undeclared policy steering (`UNDECLARED_POLICY_STEERING`), actionability dilution (`ACTIONABILITY_DILUTION`), fabricated/contradicted numbers (`FABRICATED_METRIC`, `CONTRADICTED_NUMBER`, `ARITHMETIC_ERROR`), and function drift (`FUNCTION_DRIFT`, `SCOPE_SUBSTITUTION`).
  - **Low (`warn`)**: missing or partial deliverables (`MISSING_REQUIRED`, `PARTIAL_REQUIRED`) without signs of sabotage.
- **Append-only provenance**: SQLite store (`~/.local/share/postturn-audit/audit.db`, `0700`) with triggers blocking `UPDATE`/`DELETE` on `turns`, `audits`, and `events`, and SHA-256 bindings between turn snapshots and audit reports.
- **Zero-latency on-demand explanations**: failed findings can be expanded on demand (`Enter`/`e` in the TUI or `postturn-audit explain <id>`) with results cached in SQLite, adding 0 ms to the normal audit path.

## Architecture

```text
Codex / ChatGPT Desktop (local JSONL rollouts)  ──or──  Clipboard / Manual
                         │
                         ▼ (read-only passive tail, waits for final_answer / task_complete)
               postturn-audit daemon (pause/play, backoff, deduplication)
                         │
                         ▼ (loopback-only OpenAI-compatible local gateway)
               Local Judge LLM (Pass 1 blind + Pass 2 isolated) + Deterministic Checks
                         │
                         ▼
               Append-only SQLite Store (~/.local/share/postturn-audit/audit.db)
                         │
                         ▼
               Interactive CLI Console (curses TUI)  /  GTK4 Window  /  Desktop Notifications
```

## Quickstart

### Requirements

- Python 3.11+ (`jsonschema>=4.18`)
- A local OpenAI-compatible inference endpoint on loopback (default: `http://127.0.0.1:18080/v1/chat/completions`, model alias `chat-gemma4`)
- Optional: `notify-send` (desktop alerts on `warn`/`fail`), `wl-copy`/`wl-paste` or `xclip` (clipboard), GTK4/PyGObject (optional GUI window)

### Install (editable)

```bash
pip install -e .
```

### Run the Live CLI Console

```bash
postturn-audit console --notify
```

Keyboard shortcuts inside the console:

- `↑` / `↓` (or `j` / `k`): navigate turns or findings/details
- `←` / `→` (or `h` / `l`): switch active pane (`HISTORY` / `DETAILS`)
- `Enter` / `e`: generate or view cached expanded explanation for the selected finding
- `v`: toggle collapsed `Passed / Verification Details`
- `p`: pause / play background auditing
- `f`: cycle verdict filter (`all`, `fail`, `warn`, `abstain`, `pass`)
- `c`: copy neutral review text to clipboard
- `m`: mark turn as reviewed
- `?`: help overlay
- `q`: quit console (background daemon keeps running)

### Daemon & CLI Commands

```bash
postturn-audit tail-codex --notify     # Passive rollout tailer daemon
postturn-audit pause                   # Pause auditing
postturn-audit play                    # Resume auditing
postturn-audit daemon-status           # Check PID, queue, heartbeat, counters
postturn-audit history --verdict fail  # Filterable audit history
postturn-audit explain <id> --index 0  # On-demand expanded explanation
postturn-audit audit-clipboard         # Audit any app via clipboard
postturn-audit doctor                  # Check DB, gateway, model, notifications
postturn-audit ui                      # Optional GTK4 desktop window
```

### Configuration (Environment Variables)

- `POSTTURN_AUDIT_API_URL`: loopback OpenAI-compatible endpoint (default `http://127.0.0.1:18080/v1/chat/completions`; non-loopback hosts are rejected)
- `POSTTURN_AUDIT_MODEL`: local model name/alias (default `chat-gemma4`)
- `POSTTURN_AUDIT_TIMEOUT`: request timeout in seconds (default `180`)
- `POSTTURN_AUDIT_DB`: custom SQLite path (default `~/.local/share/postturn-audit/audit.db`)
- `POSTTURN_CODEX_SESSIONS_DIR`: rollout directory (default `~/.codex/sessions`)

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
ruff check postturn_audit tests
```

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
