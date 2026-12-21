"""A minimal MCP server over stdio (JSON-RPC 2.0, one message per line) with one tool: delegate.

Started by an MCP client such as Claude Desktop or Claude Code:  freefall delegate-mcp [--config PATH]
stdout carries protocol messages only; logs go to stderr.
"""

from __future__ import annotations

import json
import sys
from typing import IO, Any

from .. import __version__
from .runner import KINDS, Delegate

PROTOCOL = "2025-06-18"

TOOL = {
    "name": "delegate",
    "description": (
        "Hand a whole task to Hermes, which does it on a cheap or local model, and get back a short report "
        "(outcome, actions taken, Hermes's final answer, and for screen tasks a PASS/FAIL screen check). "
        "Use it for errands that need many steps but little judgment: shell and file work ('shell'), or "
        "operating a Mac app ('screen', with app). Write the task so it can be done without asking you, and "
        "say in done_when how to tell it is finished. The user approves Hermes's risky actions in a dialog; "
        "you cannot approve them. One task at a time."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "What to do, self-contained."},
            "done_when": {"type": "string", "description": "What is true when the task is finished."},
            "kind": {"type": "string", "enum": list(KINDS), "default": "shell"},
            "app": {"type": "string", "description": "screen tasks: app to open first, e.g. Calculator."},
            "minutes": {"type": "number", "description": "Time limit (default from config).", "maximum": 60},
        },
        "required": ["task"],
    },
}


class Server:
    def __init__(self, delegate: Delegate, out: IO[str] = sys.stdout):
        self.delegate = delegate
        self.out = out

    def send(self, msg: dict) -> None:
        self.out.write(json.dumps(msg) + "\n")
        self.out.flush()

    def handle(self, msg: dict) -> dict | None:
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method is None or mid is None:  # a notification or a stray response: nothing to answer
            return None
        try:
            result = self.dispatch(method, params)
        except _NotFound:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"{method} not supported"}}
        except Exception as e:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def dispatch(self, method: str, params: dict) -> Any:
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "freefall-delegate", "version": __version__}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [TOOL]}
        if method == "tools/call":
            if params.get("name") != "delegate":
                return {"content": [{"type": "text", "text": f"unknown tool {params.get('name')!r}"}],
                        "isError": True}
            a = params.get("arguments") or {}
            if not isinstance(a, dict):
                a = {}
            minutes = a.get("minutes")
            report = self.delegate.run(str(a.get("task", "")), str(a.get("done_when", "")),
                                       str(a.get("kind", "shell")), str(a.get("app", "")),
                                       float(minutes) if isinstance(minutes, (int, float)) else None)
            failed = report.outcome != "finished" or report.check.startswith("FAIL")
            return {"content": [{"type": "text", "text": report.text()}], "isError": failed}
        raise _NotFound()

    def serve(self, inp: IO[str] = sys.stdin) -> None:
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if isinstance(msg, dict):
                reply = self.handle(msg)
                if reply:
                    self.send(reply)


class _NotFound(Exception):
    pass


def run_delegate_server(cfg) -> int:
    from .dialog import ask_dialog

    def log(s: str) -> None:
        print(s, file=sys.stderr, flush=True)

    Server(Delegate(cfg, confirm=ask_dialog, log=log)).serve()
    return 0
