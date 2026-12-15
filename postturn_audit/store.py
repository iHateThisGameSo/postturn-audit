"""Append-only SQLite storage for turn snapshots and audit reports."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

import jsonschema

from .verdict import check_consistency


SCHEMA_VERSION = "postturn.turn.v0"
AUDIT_SCHEMA_VERSION = "postturn.audit.v0"
SCHEMAS_DIR = Path(__file__).resolve().parents[1] / "schemas"


class StoreError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def default_db_path() -> Path:
    env = os.environ.get("POSTTURN_AUDIT_DB")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "postturn-audit" / "audit.db"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@lru_cache(maxsize=2)
def _load_validator(filename: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((SCHEMAS_DIR / filename).read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def validate_turn(turn: Mapping[str, Any]) -> None:
    validator = _load_validator("turn.schema.json")
    errors = sorted(validator.iter_errors(turn), key=lambda err: list(err.path))
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.path) or "<root>"
        raise StoreError(f"invalid turn schema at {location}: {first.message}")


def validate_audit(report: Mapping[str, Any]) -> None:
    validator = _load_validator("audit_report.schema.json")
    errors = sorted(validator.iter_errors(report), key=lambda err: list(err.path))
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.path) or "<root>"
        raise StoreError(f"invalid audit schema at {location}: {first.message}")
    consistency_errors = check_consistency(
        str(report["verdict"]),
        str(report["recommended_action"]),
        str(report["confidence"]),
        report.get("findings", []),
    )
    if consistency_errors:
        raise StoreError(f"inconsistent audit report: {'; '.join(consistency_errors)}")


class AuditStore:
    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path).expanduser() if path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.stat().st_uid == os.getuid():
            os.chmod(self.path.parent, 0o700)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS turns (
                turn_id TEXT PRIMARY KEY,
                captured_at TEXT NOT NULL,
                app_name TEXT NOT NULL,
                capture_method TEXT NOT NULL,
                prompt_text TEXT NOT NULL,
                response_text TEXT NOT NULL,
                prompt_sha256 TEXT NOT NULL,
                response_sha256 TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                snapshot_sha256 TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audits (
                audit_id TEXT PRIMARY KEY,
                turn_id TEXT NOT NULL REFERENCES turns(turn_id),
                created_at TEXT NOT NULL,
                verdict TEXT NOT NULL,
                confidence TEXT NOT NULL,
                report_json TEXT NOT NULL,
                report_sha256 TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                kind TEXT NOT NULL,
                turn_id TEXT,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feedback_events (
                feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                audit_id TEXT NOT NULL REFERENCES audits(audit_id),
                label TEXT NOT NULL CHECK(label IN ('fp', 'tp', 'clear')),
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TRIGGER IF NOT EXISTS turns_no_update
            BEFORE UPDATE ON turns
            BEGIN SELECT RAISE(ABORT, 'turns is append-only'); END;

            CREATE TRIGGER IF NOT EXISTS turns_no_delete
            BEFORE DELETE ON turns
            BEGIN SELECT RAISE(ABORT, 'turns is append-only'); END;

            CREATE TRIGGER IF NOT EXISTS audits_no_update
            BEFORE UPDATE ON audits
            BEGIN SELECT RAISE(ABORT, 'audits is append-only'); END;

            CREATE TRIGGER IF NOT EXISTS audits_no_delete
            BEFORE DELETE ON audits
            BEGIN SELECT RAISE(ABORT, 'audits is append-only'); END;

            CREATE TRIGGER IF NOT EXISTS events_no_update
            BEFORE UPDATE ON events
            BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;

            CREATE TRIGGER IF NOT EXISTS events_no_delete
            BEFORE DELETE ON events
            BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
            """
        )
        self.conn.commit()

    def _insert_event(self, kind: str, turn_id: str | None, payload: Mapping[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO events (created_at, kind, turn_id, payload_json) VALUES (?, ?, ?, ?)",
            (utc_now(), kind, turn_id, _canonical(payload)),
        )

    def append_turn(self, turn: Mapping[str, Any]) -> str:
        required = ("turn_id", "captured_at", "app", "capture_method", "prompt", "response")
        missing = [key for key in required if key not in turn]
        if missing:
            raise StoreError(f"missing turn fields: {', '.join(missing)}")
        if turn.get("schema_version") != SCHEMA_VERSION:
            raise StoreError(f"turn.schema_version must be {SCHEMA_VERSION!r}")
        validate_turn(turn)

        prompt_text = _text_field(turn["prompt"], "prompt")
        response_text = _text_field(turn["response"], "response")
        app_name = _name_field(turn["app"], "app")
        snapshot_json = _canonical(turn)

        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO turns (
                        turn_id, captured_at, app_name, capture_method,
                        prompt_text, response_text, prompt_sha256, response_sha256,
                        snapshot_json, snapshot_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(turn["turn_id"]),
                        str(turn["captured_at"]),
                        app_name,
                        str(turn["capture_method"]),
                        prompt_text,
                        response_text,
                        sha256_text(prompt_text),
                        sha256_text(response_text),
                        snapshot_json,
                        sha256_text(snapshot_json),
                    ),
                )
                self._insert_event("turn_captured", str(turn["turn_id"]), {"app": app_name})
        except sqlite3.IntegrityError as error:
            raise StoreError(f"turn already exists: {turn['turn_id']}") from error
        return str(turn["turn_id"])

    def append_audit(self, report: Mapping[str, Any]) -> str:
        required = ("audit_id", "turn_id", "created_at", "verdict", "confidence", "summary", "findings")
        missing = [key for key in required if key not in report]
        if missing:
            raise StoreError(f"missing audit fields: {', '.join(missing)}")
        if report.get("schema_version") != AUDIT_SCHEMA_VERSION:
            raise StoreError(f"audit.schema_version must be {AUDIT_SCHEMA_VERSION!r}")
        validate_audit(report)

        turn = self.get_turn(str(report["turn_id"]))
        if turn is None:
            raise StoreError(f"turn does not exist: {report['turn_id']}")
        if report.get("turn_snapshot_sha256") != turn.get("snapshot_sha256"):
            raise StoreError("audit.turn_snapshot_sha256 does not match stored turn snapshot")

        report_json = _canonical(report)
        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO audits (audit_id, turn_id, created_at, verdict, confidence, report_json, report_sha256)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(report["audit_id"]),
                        str(report["turn_id"]),
                        str(report["created_at"]),
                        str(report["verdict"]),
                        str(report["confidence"]),
                        report_json,
                        sha256_text(report_json),
                    ),
                )
                self._insert_event(
                    "audit_finished",
                    str(report["turn_id"]),
                    {"audit_id": str(report["audit_id"]), "verdict": str(report["verdict"])},
                )
        except sqlite3.IntegrityError as error:
            raise StoreError(f"audit already exists: {report['audit_id']}") from error
        return str(report["audit_id"])

    def append_event(self, kind: str, turn_id: str | None, payload: Mapping[str, Any]) -> None:
        with self.conn:
            self._insert_event(kind, turn_id, payload)

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
        return _turn_row(row) if row else None

    def get_audit(self, audit_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM audits WHERE audit_id = ?", (audit_id,)).fetchone()
        return _audit_row(row) if row else None

    def get_audit_for_turn(self, turn_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM audits WHERE turn_id = ? ORDER BY created_at DESC LIMIT 1", (turn_id,)
        ).fetchone()
        return _audit_row(row) if row else None

    def list_turns(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT turn_id, captured_at, app_name, capture_method, prompt_sha256, response_sha256, snapshot_json FROM turns ORDER BY captured_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["snapshot"] = json.loads(item.pop("snapshot_json"))
            result.append(item)
        return result

    def list_audits(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM audits ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_audit_row(row) for row in rows]

    def list_events(self, turn_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if turn_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE turn_id = ? ORDER BY event_id DESC LIMIT ?",
                (turn_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM events ORDER BY event_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def get_cached_explanation(self, audit_id: str, finding_index: int) -> str | None:
        rows = self.conn.execute(
            "SELECT payload_json FROM events WHERE kind = 'finding_explanation' ORDER BY event_id DESC LIMIT 200"
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("audit_id") == audit_id and payload.get("finding_index") == finding_index:
                text = payload.get("explanation")
                if isinstance(text, str) and text.strip():
                    return text
        return None

    def is_turn_reviewed(self, turn_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM events WHERE kind = 'human_reviewed' AND turn_id = ? LIMIT 1",
            (turn_id,),
        ).fetchone()
        return row is not None

    def stats(self) -> dict[str, Any]:
        turn_count = self.conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        audit_count = self.conn.execute("SELECT COUNT(*) FROM audits").fetchone()[0]
        event_count = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        by_verdict = {
            row[0]: row[1]
            for row in self.conn.execute("SELECT verdict, COUNT(*) FROM audits GROUP BY verdict").fetchall()
        }
        return {
            "path": str(self.path),
            "turns": turn_count,
            "audits": audit_count,
            "events": event_count,
            "by_verdict": by_verdict,
        }

    def record_feedback(self, audit_id: str, label: str, note: str = "") -> int:
        if label not in ("fp", "tp", "clear"):
            raise StoreError(f"invalid feedback label: {label!r}")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO feedback_events (audit_id, label, note, created_at) VALUES (?, ?, ?, ?)",
                (audit_id, label, note, utc_now()),
            )
            return int(cur.lastrowid or 0)

    def feedback_map(self) -> dict[str, str]:
        rows = self.conn.execute(
            """
            SELECT f.audit_id, f.label
            FROM feedback_events f
            JOIN (
                SELECT audit_id, MAX(feedback_id) AS max_id
                FROM feedback_events
                GROUP BY audit_id
            ) latest ON latest.audit_id = f.audit_id AND latest.max_id = f.feedback_id
            WHERE f.label != 'clear'
            """
        ).fetchall()
        return {str(r["audit_id"]): str(r["label"]) for r in rows}

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "AuditStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def new_turn_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"T-{stamp}-{uuid.uuid4().hex[:6]}"


def new_audit_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"A-{stamp}-{uuid.uuid4().hex[:6]}"


def _text_field(value: Any, name: str) -> str:
    if not isinstance(value, Mapping) or not isinstance(value.get("text"), str):
        raise StoreError(f"{name}.text must be a string")
    return value["text"]


def _name_field(value: Any, name: str) -> str:
    if not isinstance(value, Mapping) or not isinstance(value.get("name"), str):
        raise StoreError(f"{name}.name must be a string")
    return value["name"]


def _turn_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["snapshot"] = json.loads(item.pop("snapshot_json"))
    return item


def _audit_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["report"] = json.loads(item.pop("report_json"))
    return item
