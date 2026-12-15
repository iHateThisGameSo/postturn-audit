"""Guarded OpenAI Responses API backend for postturn-audit (project: eval)."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .judge import JudgeConfig, JudgeError


DEFAULT_OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"
DEFAULT_GUARD_SCRIPT = Path.home() / "docs" / "openai-creditos" / "bin" / "creditos_openai.py"
DEFAULT_PROJECT = "eval"
DEFAULT_KEY_ENV = "OPENAI_API_KEY_EVAL"
DEFAULT_COFRE_PROFILE = "openai-eval"


def _estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 3))


def _guard_script_path() -> Path:
    env = os.environ.get("POSTTURN_OPENAI_GUARD")
    return Path(env).expanduser() if env else DEFAULT_GUARD_SCRIPT


def _cofre_bin() -> Path | None:
    if os.environ.get("POSTTURN_OPENAI_NO_COFRE") == "1":
        return None
    found = shutil.which("cofre")
    if found:
        return Path(found)
    fallback = Path.home() / "bin" / "cofre"
    return fallback if fallback.exists() else None


def is_openai_available() -> bool:
    """Return True if OpenAI API can be called via env key or cofre + guard script."""
    if os.environ.get(DEFAULT_KEY_ENV, "").strip():
        return True
    return _cofre_bin() is not None and _guard_script_path().exists()


def _run_guard(args: list[str]) -> dict[str, Any]:
    script = _guard_script_path()
    if not script.exists():
        raise JudgeError(f"OpenAI budget guard not found: {script}")
    proc = subprocess.run(
        ["python3", str(script), *args],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode == 3:
        raise JudgeError(f"OpenAI budget guard refused call (exit 3): {(proc.stdout or proc.stderr).strip()[:200]}")
    if proc.returncode != 0:
        raise JudgeError(f"OpenAI budget guard failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:200]}")
    out = (proc.stdout or "").strip()
    try:
        return json.loads(out) if out.startswith("{") else {"raw": out}
    except json.JSONDecodeError:
        return {"raw": out}


def extract_responses_text(body: dict[str, Any]) -> str:
    """Extract plain assistant text from an OpenAI /v1/responses JSON payload."""
    if isinstance(body.get("output_text"), str) and body["output_text"].strip():
        return body["output_text"].strip()
    parts: list[str] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict):
                txt = content.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
    if parts:
        return "\n".join(parts)
    raise JudgeError(f"OpenAI Responses payload contained no text output: {str(body)[:200]}")


def check_openai_budget(
    messages: list[dict[str, str]],
    *,
    model: str = DEFAULT_OPENAI_MODEL,
    max_tokens: int = 1600,
    mode: str = "standard",
) -> dict[str, Any]:
    """Run a zero-cost budget check via creditos_openai.py (no network call)."""
    prompt_blob = "\n".join(str(m.get("content", "")) for m in messages)
    tin = _estimate_tokens(prompt_blob)
    return _run_guard(
        [
            "check",
            "--projeto",
            DEFAULT_PROJECT,
            "--modelo",
            model,
            "--modo",
            mode,
            "--tokens-in",
            str(tin),
            "--tokens-out",
            str(max_tokens),
        ]
    )


def call_openai_responses(
    messages: list[dict[str, str]],
    config: JudgeConfig,
    *,
    max_tokens: int = 1600,
    api_url: str = DEFAULT_OPENAI_RESPONSES_URL,
) -> str:
    """Call OpenAI /v1/responses strictly under creditos_openai.py budget guard and OPENAI_API_KEY_EVAL."""
    model = config.model
    if model in ("chat-gemma4", "abliterated-gemma4", "gemma4-26b-a4b"):
        model = os.environ.get("POSTTURN_OPENAI_MODEL", DEFAULT_OPENAI_MODEL)

    instructions_parts = [str(m.get("content", "")) for m in messages if m.get("role") == "system"]
    input_items = [
        {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
        for m in messages
        if m.get("role") != "system"
    ]
    payload: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "max_output_tokens": max_tokens,
    }
    if instructions_parts:
        payload["instructions"] = "\n\n".join(instructions_parts)

    api_key = os.environ.get(DEFAULT_KEY_ENV, "").strip()
    if not api_key:
        cofre = _cofre_bin()
        guard = _guard_script_path()
        if cofre is None or not guard.exists():
            raise JudgeError(
                f"{DEFAULT_KEY_ENV} is not set and cofre/guard unavailable. Switch back to local backend."
            )
        sub_env = dict(os.environ)
        sub_env["OPENAI_CREDITOS_PERMITIR_REDE"] = "1"
        try:
            proc = subprocess.run(
                [
                    str(cofre),
                    "run",
                    DEFAULT_COFRE_PROFILE,
                    "--",
                    str(guard),
                    "responder",
                    "--projeto",
                    DEFAULT_PROJECT,
                    "--executar",
                ],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                env=sub_env,
                timeout=max(30, int(config.timeout_seconds) + 15),
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise JudgeError(f"OpenAI cofre responder error: {error}") from error
        if proc.returncode == 3:
            raise JudgeError(f"OpenAI budget guard refused call (exit 3): {(proc.stdout or proc.stderr).strip()[:200]}")
        if proc.returncode != 0:
            raise JudgeError(
                f"OpenAI cofre responder failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:200]}"
            )
        try:
            body = json.loads((proc.stdout or "").strip())
        except json.JSONDecodeError as error:
            raise JudgeError(f"invalid JSON from OpenAI cofre responder: {error}") from error
        return extract_responses_text(body)

    prompt_blob = "\n".join(str(m.get("content", "")) for m in messages)
    est_in = _estimate_tokens(prompt_blob)

    reg = _run_guard(
        [
            "registrar",
            "--projeto",
            DEFAULT_PROJECT,
            "--modelo",
            model,
            "--modo",
            "standard",
            "--tokens-in",
            str(est_in),
            "--tokens-out",
            str(max_tokens),
            "--nota",
            "postturn-audit responses judge",
        ]
    )
    ref_id = str(reg.get("ref") or "")

    req = urllib.request.Request(
        api_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=config.timeout_seconds) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise JudgeError(f"OpenAI Responses API error: {error}") from error
    except json.JSONDecodeError as error:
        raise JudgeError(f"invalid JSON from OpenAI Responses API: {error}") from error

    usage = body.get("usage") or {}
    real_in = usage.get("input_tokens")
    real_out = usage.get("output_tokens")
    if ref_id and isinstance(real_in, int) and isinstance(real_out, int):
        try:
            _run_guard(
                [
                    "ajustar",
                    "--projeto",
                    DEFAULT_PROJECT,
                    "--ref",
                    ref_id,
                    "--tokens-in",
                    str(real_in),
                    "--tokens-out",
                    str(real_out),
                ]
            )
        except JudgeError:
            pass

    return extract_responses_text(body)
