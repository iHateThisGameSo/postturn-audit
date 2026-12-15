"""Loopback-only, read-only Chrome DevTools Protocol (CDP) adapter for Grok Bot.

Works even when the Grok Bot Electron window is minimized or occluded.
Strictly read-only: only executes a side-effect-free DOM read via Runtime.evaluate
and refuses any non-loopback CDP URL.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .rollout_tail import ExtractedTurn, _is_internal_bus_ping
from .store import sha256_text


DEFAULT_GROK_CDP_URL = "http://127.0.0.1:9229"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Side-effect-free JS snapshot: reads visible/background article messages and streaming button state.
_READONLY_DOM_JS = r"""
(() => {
  const stopRe = /(stop|cancel|parar|interromper)/i;
  const buttons = Array.from(document.querySelectorAll('button,[role="button"]'));
  const streaming = buttons.some(b => {
    const label = (b.getAttribute('aria-label') || b.innerText || '').trim();
    return label && stopRe.test(label) && b.offsetParent !== null;
  });
  const articles = Array.from(document.querySelectorAll('article,[role="article"]'));
  const topArticles = articles.filter(el => !el.parentElement || !el.parentElement.closest('article,[role="article"]'));
  const messages = topArticles.map(el => {
    const header = (el.getAttribute('aria-label') || '').trim();
    const text = (el.innerText || el.textContent || '').trim();
    return { header, text };
  }).filter(m => m.text.length > 0);
  return {
    title: document.title || 'Grok Bot',
    url: location.href || '',
    streaming,
    messages
  };
})()
"""


def _assert_loopback(url: str) -> None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise RuntimeError(f"refusing non-loopback CDP endpoint: {url!r}")


def _ws_eval_readonly(ws_url: str, expression: str, timeout: float = 3.0) -> Any:
    """Minimal stdlib RFC 6455 WebSocket client for a single CDP Runtime.evaluate call."""
    _assert_loopback(ws_url)
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    key = base64.b64encode(os.urandom(16)).decode("ascii")
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(handshake)
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket closed during handshake")
            resp += chunk
        if b"101" not in resp.split(b"\r\n", 1)[0]:
            raise RuntimeError("CDP WebSocket upgrade rejected")

        payload = json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True, "awaitPromise": False},
            }
        ).encode("utf-8")

        # Client-to-server frames must be masked per RFC 6455.
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])  # FIN + text frame
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked)

        # Read response frames until we see id=1
        buf = resp.split(b"\r\n\r\n", 1)[1]
        while True:
            while len(buf) < 2:
                chunk = sock.recv(65536)
                if not chunk:
                    raise RuntimeError("CDP WebSocket closed before response")
                buf += chunk
            b0, b1 = buf[0], buf[1]
            opcode = b0 & 0x0F
            is_masked = bool(b1 & 0x80)
            plen = b1 & 0x7F
            offset = 2
            if plen == 126:
                while len(buf) < offset + 2:
                    buf += sock.recv(65536)
                plen = struct.unpack("!H", buf[offset : offset + 2])[0]
                offset += 2
            elif plen == 127:
                while len(buf) < offset + 8:
                    buf += sock.recv(65536)
                plen = struct.unpack("!Q", buf[offset : offset + 8])[0]
                offset += 8
            if is_masked:
                offset += 4
            while len(buf) < offset + plen:
                chunk = sock.recv(65536)
                if not chunk:
                    raise RuntimeError("CDP WebSocket truncated frame")
                buf += chunk
            frame_data = buf[offset : offset + plen]
            buf = buf[offset + plen :]
            if opcode == 0x8:  # close
                break
            if opcode != 0x1:  # non-text
                continue
            msg = json.loads(frame_data.decode("utf-8", errors="replace"))
            if msg.get("id") == 1:
                return ((msg.get("result") or {}).get("result") or {}).get("value")
    return None


def parse_cdp_snapshot(snapshot: dict[str, Any], *, include_bus_pings: bool = False) -> list[ExtractedTurn]:
    """Convert a read-only CDP DOM snapshot into completed ExtractedTurn objects."""
    if not isinstance(snapshot, dict) or snapshot.get("streaming"):
        return []
    messages = snapshot.get("messages") or []
    if len(messages) < 2:
        return []

    title = str(snapshot.get("title") or "Grok Bot").strip()
    session_id = f"grok-cdp-{sha256_text(title)[:12]}"
    turns: list[ExtractedTurn] = []
    prior_chunks: list[str] = []

    # Classify bubbles by header OR first line of text; skip UI notification banners.
    user_markers = ("you", "você", "voce", "user", "persio")
    asst_markers = ("grok", "assistant", "agenty", "veppy", "veepy", "djeeny", "sunny", "sentry")
    banner_prefixes = ("messaged", "message from", "delivered", "sent to ")

    pending_prompt: str | None = None
    for idx_m, item in enumerate(messages):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        header = str(item.get("header") or "").strip().lower()
        if not text:
            continue
        lines = text.splitlines()
        first_line = lines[0].strip().lower() if lines else ""
        if any(first_line.startswith(bp) for bp in banner_prefixes):
            continue
        is_user = any(h in header for h in user_markers) or first_line in user_markers
        is_asst = any(h in header for h in asst_markers) or first_line in asst_markers
        if not is_user and not is_asst:
            is_user = pending_prompt is None and (idx_m % 2 == 0)
            is_asst = not is_user

        # Strip redundant leading speaker label line (e.g. "You\n\n..." or "Agenty\n\n...")
        body_text = "\n".join(lines[1:]).strip() if (first_line in user_markers or first_line in asst_markers) and len(lines) > 1 else text
        if not body_text:
            continue

        if is_user:
            if not include_bus_pings and _is_internal_bus_ping(body_text):
                pending_prompt = None
                continue
            pending_prompt = body_text
        elif is_asst and pending_prompt:
            t_idx = len(turns)
            key = sha256_text(f"grok-cdp:{sha256_text(pending_prompt)}:{sha256_text(body_text)}")
            prior_blob = "\n".join(prior_chunks)[-8000:] if prior_chunks else ""
            turns.append(
                ExtractedTurn(
                    turn_key=key,
                    session_id=session_id,
                    rollout_path=f"cdp://{title}",
                    turn_index=t_idx,
                    prompt=pending_prompt,
                    response=body_text,
                    model="Grok",
                    provider="xAI",
                    app_name="GrokBot",
                    capture_method="atspi",
                    prior_context=prior_blob,
                )
            )
            prior_chunks.append(f"{pending_prompt}\n{body_text}")
            if len(prior_chunks) > 8:
                del prior_chunks[:-8]
            pending_prompt = None
    return turns


def poll_grok_cdp(cdp_url: str | None = None) -> list[ExtractedTurn]:
    """Poll Grok Bot's loopback CDP endpoint read-only and return completed turns."""
    base = (cdp_url or os.environ.get("POSTTURN_GROK_CDP_URL") or DEFAULT_GROK_CDP_URL).rstrip("/")
    try:
        _assert_loopback(base)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{base}/json/list", timeout=1.5) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    turns: list[ExtractedTurn] = []
    for target in targets or []:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        ws_url = target.get("webSocketDebuggerUrl")
        if not isinstance(ws_url, str) or not ws_url.startswith("ws://"):
            continue
        try:
            snap = _ws_eval_readonly(ws_url, _READONLY_DOM_JS, timeout=2.5)
            if isinstance(snap, dict):
                turns.extend(parse_cdp_snapshot(snap))
        except Exception:
            continue
    return turns
