"""Talks to the Freefall overlay helper over a local Unix socket (standard library only).

Hermes loads this plugin in its own Python, where Freefall is not installed, so nothing here may
import freefall. One request per connection: a JSON line in, a JSON line back.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

PROTOCOL_VERSION = 1
MAX_REPLY = 64 * 1024


def socket_path() -> Path:
    env = os.environ.get("FREEFALL_GUIDE_SOCKET")
    return Path(env).expanduser() if env else Path.home() / ".freefall" / "guide.sock"


def send(message: dict, timeout: float = 2.0) -> dict:
    """Send one request; never raises. Failures come back as {"ok": False, "error": ...}."""
    path = socket_path()
    if not hasattr(socket, "AF_UNIX"):
        return {"ok": False, "error": "Guide mode needs a Unix socket (macOS or Linux)."}
    if not path.exists():
        return {"ok": False, "error": "The Freefall overlay is not running. Ask the user to start it with `freefall guide`."}
    payload = json.dumps({"v": PROTOCOL_VERSION, **message}).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(path))
            s.sendall(payload)
            buf = b""
            while b"\n" not in buf and len(buf) < MAX_REPLY:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
    except OSError as exc:
        return {"ok": False, "error": f"Could not reach the Freefall overlay ({exc.__class__.__name__}). Is `freefall guide` running?"}
    try:
        reply = json.loads(buf.split(b"\n", 1)[0] or b"null")
    except ValueError:
        return {"ok": False, "error": "The Freefall overlay sent a reply that is not JSON."}
    if not isinstance(reply, dict):
        return {"ok": False, "error": "The Freefall overlay sent an empty reply."}
    return reply
