"""A small Agent Client Protocol (ACP) client: JSON-RPC 2.0 over an agent's stdin/stdout.

Spec: https://agentclientprotocol.com. Only what Freefall needs: initialize, session/new,
session/prompt, session/cancel, and the agent's session/update notifications and
session/request_permission requests. File-system and terminal requests are refused (we don't
advertise them), so the agent uses its own tools for those.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable

PROTOCOL_VERSION = 1

Notification = Callable[[str, dict], None]
ServerRequest = Callable[[str, dict], Any]  # return a result, or raise RPCError


class ACPError(RuntimeError):
    pass


class RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


METHOD_NOT_FOUND = -32601


class ACPClient:
    def __init__(self, command: list[str] | str, on_notification: Notification, on_request: ServerRequest,
                 cwd: str | None = None, env: dict[str, str] | None = None):
        self.command = shlex.split(command) if isinstance(command, str) else list(command)
        self.on_notification = on_notification
        self.on_request = on_request
        self.cwd = cwd
        self.env = env
        self.proc: subprocess.Popen | None = None
        self._next_id = 0
        self._pending: dict[int, Future] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self.stderr_tail: list[str] = []

    # -- lifecycle ----------------------------------------------------------------------------------------
    def start(self) -> None:
        try:
            # Own process group: Ctrl+C in the terminal reaches Freefall (which cancels cleanly), not the
            # agent, and close() can end everything the agent started (shells, drivers, subagents).
            extra: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                                     if sys.platform == "win32" else {"start_new_session": True})
            self.proc = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.cwd, env={**os.environ, **(self.env or {})}, bufsize=0, **extra,
            )
        except FileNotFoundError as e:
            raise ACPError(f"can't start {self.command[0]!r}: not found on PATH") from e
        threading.Thread(target=self._read_loop, daemon=True, name="acp-reader").start()
        threading.Thread(target=self._stderr_loop, daemon=True, name="acp-stderr").start()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(3)
        except subprocess.TimeoutExpired:
            self._signal(p, signal.SIGTERM)
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                self._signal(p, getattr(signal, "SIGKILL", signal.SIGTERM))
        self._signal(p, signal.SIGTERM)  # children of an agent that exited on its own
        self._fail_pending(ACPError("the agent closed"))

    @staticmethod
    def _signal(p: subprocess.Popen, sig: int) -> None:
        try:
            if sys.platform == "win32":
                p.kill() if sig != signal.SIGTERM else p.terminate()
            else:
                os.killpg(p.pid, sig)  # the whole group: the agent and everything it started
        except (ProcessLookupError, PermissionError, OSError):
            pass

    # -- calls -------------------------------------------------------------------------------------------------
    def request(self, method: str, params: dict, timeout: float | None = 60) -> Any:
        return self.request_async(method, params).result_or_raise(timeout)

    def request_async(self, method: str, params: dict) -> _Call:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            fut: Future = Future()
            self._pending[rid] = fut
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return _Call(fut, method, self)

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # -- plumbing ----------------------------------------------------------------------------------------------
    def _send(self, msg: dict) -> None:
        if not self.alive:
            raise ACPError(self._dead_message())
        data = (json.dumps(msg) + "\n").encode()
        with self._write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise ACPError(self._dead_message()) from e

    def _dead_message(self) -> str:
        tail = " | ".join(self.stderr_tail[-3:])
        return "the Hermes ACP process is not running" + (f" ({tail})" if tail else "")

    def _read_loop(self) -> None:
        proc = self.proc
        try:
            for raw in proc.stdout:
                try:
                    self._handle_line(raw)
                except Exception:  # noqa: BLE001 - one bad message must not kill the reader
                    continue
        finally:
            self._fail_pending(ACPError(self._dead_message()))

    def _handle_line(self, raw: bytes) -> None:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return  # agents sometimes log to stdout; ignore non-JSON lines
        if not isinstance(msg, dict):
            return
        rid = msg.get("id")
        if rid is not None and not isinstance(rid, (int, str)):
            return  # JSON-RPC ids are numbers or strings
        if "method" in msg and rid is not None:
            threading.Thread(target=self._serve, args=(msg,), daemon=True).start()
        elif "method" in msg:
            try:
                self.on_notification(msg["method"], msg.get("params") or {})
            except Exception:  # noqa: BLE001 - a UI bug must not kill the reader
                pass
        elif rid is not None:
            with self._lock:
                fut = self._pending.pop(rid, None)
            if fut is not None and not fut.done():
                if "error" in msg:
                    err = msg["error"] if isinstance(msg["error"], dict) else {}
                    fut.set_exception(RPCError(err.get("code", -1), str(err.get("message", "")), err.get("data")))
                else:
                    fut.set_result(msg.get("result"))

    def _stderr_loop(self) -> None:
        proc = self.proc
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self.stderr_tail = (self.stderr_tail + [line[:300]])[-20:]

    def _serve(self, msg: dict) -> None:
        try:
            result = self.on_request(msg["method"], msg.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        except RPCError as e:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": e.code, "message": e.message}}
        except Exception as e:  # noqa: BLE001
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}}
        try:
            self._send(reply)
        except ACPError:
            pass

    def _fail_pending(self, exc: Exception) -> None:
        with self._lock:
            pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)


class _Call:
    def __init__(self, fut: Future, method: str, client: ACPClient):
        self.fut, self.method, self.client = fut, method, client

    def done(self) -> bool:
        return self.fut.done()

    def result_or_raise(self, timeout: float | None) -> Any:
        try:
            return self.fut.result(timeout)
        except FutureTimeout as e:
            raise ACPError(f"{self.method}: no answer from the agent in {timeout:g}s") from e
        except RPCError as e:
            raise ACPError(f"{self.method} failed: {e.message}") from e
