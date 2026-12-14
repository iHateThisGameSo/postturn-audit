"""Read-only environment doctor for the local post-turn audit."""

from __future__ import annotations

import importlib.util
import json
import shutil
import urllib.parse
import urllib.request
from typing import Any

from .capture import check_atspi_readiness
from .judge import DEFAULT_API_URL, DEFAULT_MODEL
from .store import AuditStore

MODEL_ALIASES = {
    "chat-gemma4": "gemma4-26b-a4b",
    "chat-gemma4-heretic": "gemma4-26b-a4b-heretic",
}


def _get_json(url: str, timeout: float = 5.0) -> Any:
    if urllib.parse.urlparse(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"doctor only checks loopback URLs: {url}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def check_gateway(api_url: str = DEFAULT_API_URL, model: str = DEFAULT_MODEL) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(api_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    result: dict[str, Any] = {"url": base, "health": False, "model_present": False, "model": model}
    try:
        health = _get_json(f"{base}/health")
        result["health"] = bool(health.get("ok"))
    except Exception as error:  # noqa: BLE001 - doctor reports, never raises
        result["error"] = f"{type(error).__name__}: {error}"
        return result
    try:
        models = _get_json(f"{base}/v1/models").get("data", [])
        ids = {item.get("id") for item in models}
        resolved = MODEL_ALIASES.get(model, model)
        result["resolved_model"] = resolved
        result["model_present"] = model in ids or resolved in ids
        result["model_count"] = len(models)
    except Exception as error:  # noqa: BLE001
        result["models_error"] = f"{type(error).__name__}: {error}"
    return result


def check_atspi(app: str) -> dict[str, Any]:
    try:
        return check_atspi_readiness(app)
    except Exception as error:  # noqa: BLE001
        return {"app_filter": app, "ready": False, "error": f"{type(error).__name__}: {error}"}


def check_tools() -> dict[str, bool]:
    tools = {"notify-send": bool(shutil.which("notify-send"))}
    tools["clipboard"] = any(shutil.which(cmd) for cmd in ("wl-paste", "xclip", "xsel"))
    tools["gtk4"] = importlib.util.find_spec("gi") is not None
    return tools


def run_doctor(store: AuditStore, *, app: str = "ChatGPT", api_url: str = DEFAULT_API_URL, model: str = DEFAULT_MODEL) -> dict[str, Any]:
    db = {"path": str(store.path), "stats": store.stats()}
    gateway = check_gateway(api_url, model)
    atspi = check_atspi(app)
    tools = check_tools()
    ready = bool(gateway.get("health") and gateway.get("model_present") and atspi.get("ready"))
    return {"ready": ready, "db": db, "gateway": gateway, "atspi": atspi, "tools": tools}


def format_doctor(result: dict[str, Any]) -> str:
    def mark(ok: bool) -> str:
        return "[ok]" if ok else "[!]"

    lines = [f"{mark(result['ready'])} pronto para auditar via AT-SPI" if result["ready"] else f"{mark(False)} pendências encontradas"]
    lines.append(f"{mark(True)} banco: {result['db']['path']} ({result['db']['stats'].get('turns', 0)} turnos, {result['db']['stats'].get('audits', 0)} auditorias)")
    gateway = result["gateway"]
    lines.append(f"{mark(bool(gateway.get('health')))} gateway: {gateway['url']} {'online' if gateway.get('health') else 'offline'}")
    resolved = gateway.get("resolved_model")
    suffix = f" (alias -> {resolved})" if resolved and resolved != gateway["model"] else ""
    lines.append(
        f"{mark(bool(gateway.get('model_present')))} modelo {gateway['model']}{suffix}: "
        f"{'presente' if gateway.get('model_present') else 'ausente'}"
    )
    atspi = result["atspi"]
    if atspi.get("error"):
        lines.append(f"{mark(False)} AT-SPI: {atspi['error']}")
    else:
        lines.append(
            f"{mark(bool(atspi.get('ready')))} AT-SPI {atspi.get('app_filter')}: "
            f"{atspi.get('apps_matched', 0)} app(s), {atspi.get('text_nodes', 0)} nó(s) de texto"
        )
        if atspi.get("hint"):
            lines.append(f"    -> {atspi['hint']}")
    tools = result["tools"]
    lines.append(f"{mark(tools.get('notify-send', False))} notificações (notify-send)")
    lines.append(f"{mark(tools.get('clipboard', False))} fallback de clipboard")
    lines.append(f"{mark(tools.get('gtk4', False))} GTK4/PyGObject para a janela")
    return "\n".join(lines)
