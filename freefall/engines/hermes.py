"""HermesEngine: Freefall's panel, voice and supervision in front of Hermes Agent, over ACP.

Hermes does the work (its own tools: computer use, browser, shell, subagents, MCP). Freefall shows
what it is doing, routes every permission request to the user's confirm card, and stops it.
Same public API as `agent.Agent`, so the panel and terminal front ends work unchanged.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

from .. import __version__
from ..config import Config
from ..llm import ToolCall
from .acp import METHOD_NOT_FOUND, PROTOCOL_VERSION, ACPClient, ACPError, RPCError

Emit = Callable[[str, dict], None]
Confirm = Callable[[ToolCall, str], str]


def _text_of(content: Any) -> str:
    """Text from an ACP content block (or list of them)."""
    if isinstance(content, list):
        return "".join(_text_of(c) for c in content)
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text", ""))
        if "content" in content:  # tool-call content wrapper
            return _text_of(content["content"])
    return ""


def _short(v: Any, n: int = 60) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 3] + "..."


def permission_label(params: dict) -> str:
    tc = params.get("toolCall") or {}
    title = str(tc.get("title") or tc.get("kind") or "an action")
    raw = tc.get("rawInput")
    detail = ""
    if isinstance(raw, dict):
        for key in ("command", "cmd", "action", "url", "path", "text", "keys"):
            if key in raw:
                detail = f" ({_short(raw[key])})"
                break
    return f"Hermes wants to: {title}{detail}"


def choose_option(options: list[dict], answer: str) -> dict:
    """Map the user's yes / no / always to one of the agent's permission options.
    "no" (or anything else) can only ever pick a reject option; "yes" never escalates to always."""
    by_kind: dict[str, str] = {}
    for o in options:
        if isinstance(o, dict) and o.get("kind") and o.get("optionId"):
            by_kind.setdefault(str(o["kind"]), str(o["optionId"]))
    prefs = {"always": ("allow_always", "allow_once"), "yes": ("allow_once",)}.get(
        answer, ("reject_once", "reject_always"))
    for kind in prefs:
        if kind in by_kind:
            return {"outcome": {"outcome": "selected", "optionId": by_kind[kind]}}
    return {"outcome": {"outcome": "cancelled"}}


class _Stopping(Exception):
    """Stop was pressed while Hermes was starting or answering."""


class HermesEngine:
    CANCEL_GRACE = 10.0  # seconds Hermes gets to wind down after a cancel before we kill it

    def __init__(
        self,
        cfg: Config,
        emit: Emit | None = None,
        before_capture: Callable[[], None] | None = None,
        after_capture: Callable[[], None] | None = None,
        confirm: Confirm | None = None,
        *,
        command: list[str] | str | None = None,
        stop_event: threading.Event | None = None,
    ):
        self.cfg = cfg
        h = cfg.data.get("hermes", {})
        self.emit: Emit = emit or (lambda kind, data: None)
        self.confirm_cb = confirm
        self.command = command or h.get("command") or "hermes acp"
        self.cwd = os.path.expanduser(h.get("cwd") or "~")
        self.turn_timeout = float(h.get("turn_timeout", 900))
        self.model = str(h.get("model") or "").strip()  # set per session with session/set_model
        self.mode = cfg.agent.get("mode", "do")
        self.stop_event = stop_event or threading.Event()
        self.executor = None  # Hermes acts through its own driver; nothing local injects input
        self.capturer = None
        self.client: ACPClient | None = None
        self.session_id: str | None = None
        self.agent_info: dict = {}
        self.running = False
        self._turn_open = False  # a session/prompt is in flight: only then are updates/permissions accepted
        self._text: list[str] = []
        self._calls: list[dict] = []  # tool calls Hermes made in the current turn (title, kind, action)
        self.last_calls: list[dict] = []  # ... and in the last finished turn
        self._last_stop_reason = ""
        self._tools: dict[str, str] = {}
        self._lock = threading.Lock()
        self._confirm_lock = threading.Lock()  # one confirm card at a time: one click answers one request

    # -- Agent-compatible API ------------------------------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        if mode not in ("do", "guide"):
            raise ValueError("mode must be 'do' or 'guide'")
        self.mode = mode

    def reset(self) -> None:
        if not self.running:
            self.session_id = None  # the next request starts a fresh Hermes session

    def stop(self) -> None:
        self.stop_event.set()
        self._cancel()

    def info(self) -> dict[str, Any]:
        name = self.agent_info.get("title") or self.agent_info.get("name") or "Hermes"
        return {"model": f"{name} {self.agent_info.get('version', '')}".strip(), "base_url": "acp",
                "coordinate_space": "hermes", "tool_mode": "acp", "mode": self.mode, "engine": "hermes",
                "session": self.session_id}

    def close(self) -> None:
        self._turn_open = False
        if self.client:
            self.client.close()
            self.client = None
        self.session_id = None

    def run(self, user_text: str) -> str:
        if self.running:
            return "Still working on the last request."
        self.stop_event.clear()
        self.running = True
        final, reason = "", "done"
        self.emit("control", {"active": True})
        try:
            if self.mode == "guide":
                final = ("Guide mode with Hermes isn't ready yet. Switch to Do, or start Freefall with "
                         "--engine local for Guide mode.")
                self.emit("assistant", {"text": final})
            else:
                final, reason = self._turn(user_text)
        except _Stopping:
            final, reason = "Stopped.", "stopped"
        except ACPError as e:
            reason, final = "error", f"Hermes: {e}"
            self.emit("error", {"text": final})
        except Exception as e:  # noqa: BLE001
            reason, final = "error", f"{type(e).__name__}: {e}"
            self.emit("error", {"text": final})
        finally:
            self._turn_open = False  # late permission requests are now refused
            self.running = False
            self.emit("control", {"active": False})
            self.emit("done", {"text": final, "reason": reason})
        return final

    def run_step(self, prompt: str) -> tuple[str, str]:
        """One supervised step in a fresh Hermes session: (outcome, reply).

        outcome is "finished", "failed" (refusal or a Hermes limit) or "stopped". Used by HermesWorker;
        the caller owns the "control"/"done" events. Errors raise ACPError.
        """
        if self.mode != "do":
            raise ACPError("supervised steps run in Do mode only")
        self.session_id = None  # a short context per step suits small models
        self._last_stop_reason = ""
        try:
            reply, reason = self._turn(prompt)
        except _Stopping:
            return "stopped", "Stopped."
        finally:
            self._turn_open = False  # late updates and permission requests are refused from here on
        if reason == "stopped" and not self.stop_event.is_set():
            return "failed", "Hermes cancelled the step by itself."  # not the user's Stop
        if reason == "stopped":
            return "stopped", reply
        if self._last_stop_reason in ("refusal", "max_tokens", "max_turn_requests"):
            return "failed", reply
        return "finished", reply

    # -- ACP ---------------------------------------------------------------------------------------------------
    def _wait(self, call, timeout: float) -> Any:
        """Wait for a reply in short slices so Stop is noticed while Hermes starts up."""
        end = time.time() + timeout
        while not call.done():
            if self.stop_event.is_set():
                self.close()  # nothing is running yet that a cancel could wind down
                raise _Stopping()
            if time.time() > end:
                raise ACPError(f"{call.method}: no answer from Hermes in {timeout:g}s")
            time.sleep(0.05)
        return call.result_or_raise(0)

    def _connect(self) -> None:
        if self.client and self.client.alive:
            return
        self.emit("status", {"text": "Starting Hermes..."})
        self.client = ACPClient(self.command, self._on_notification, self._on_request, cwd=self.cwd)
        self.client.start()
        init = self._wait(self.client.request_async("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "freefall", "title": "Freefall", "version": __version__},
        }), 60) or {}
        self.agent_info = init.get("agentInfo") or {}
        self.session_id = None

    def _ensure_session(self) -> str:
        self._connect()
        if not self.session_id:
            res = self._wait(self.client.request_async("session/new", {"cwd": self.cwd, "mcpServers": []}), 60) or {}
            sid = res.get("sessionId")
            if not sid:
                raise ACPError("session/new returned no sessionId")
            if self.model:
                try:
                    self._wait(self.client.request_async(
                        "session/set_model", {"sessionId": sid, "modelId": self.model}), 60)
                except ACPError as e:  # running on another model would make the run meaningless
                    raise ACPError(f"Hermes would not switch to model {self.model!r}: {e}") from e
            self.session_id = sid
        return self.session_id

    def _turn(self, text: str) -> tuple[str, str]:
        sid = self._ensure_session()
        if self.stop_event.is_set():
            raise _Stopping()
        with self._lock:
            self._text, self._tools, self._calls = [], {}, []
        self._turn_open = True
        self.emit("status", {"text": "Hermes is working..."})
        call = self.client.request_async("session/prompt", {
            "sessionId": sid, "prompt": [{"type": "text", "text": text}]})
        deadline = time.time() + self.turn_timeout
        cancelled_at = None
        timed_out = False
        while not call.done():
            time.sleep(0.05)
            if not timed_out and time.time() > deadline:
                timed_out = True
                self.stop_event.set()  # a timeout winds down exactly like Stop
            if self.stop_event.is_set() and cancelled_at is None:
                self._turn_open = False  # refuse any permission asked from here on
                self._cancel()
                cancelled_at = time.time()
            if cancelled_at and time.time() - cancelled_at > self.CANCEL_GRACE:
                self.close()  # Hermes didn't wind down: end it (and its children) so nothing keeps acting
                break
        self._turn_open = False
        if timed_out:
            raise ACPError(f"no answer after {self.turn_timeout:g}s, so I stopped it")
        if self.stop_event.is_set():
            return "Stopped.", "stopped"
        result = call.result_or_raise(0) or {}
        stop_reason = result.get("stopReason", "end_turn")
        self._last_stop_reason = stop_reason
        with self._lock:
            self.last_calls = list(self._calls)
        with self._lock:
            reply = "".join(self._text).strip()
        if stop_reason == "cancelled":
            return "Stopped.", "stopped"
        if stop_reason == "refusal":
            reply = reply or "Hermes declined this request."
        elif stop_reason in ("max_tokens", "max_turn_requests"):
            reply = (reply + "\n" if reply else "") + "(Hermes hit its limit before finishing.)"
        reply = reply or "Done."
        self.emit("assistant", {"text": reply})
        return reply, "done"

    def _cancel(self) -> None:
        client, sid = self.client, self.session_id  # stop() runs on another thread than the turn
        if client and client.alive and sid:
            try:
                client.notify("session/cancel", {"sessionId": sid})
            except Exception:  # noqa: BLE001 - a failed cancel must never break Stop
                pass

    # -- agent → us --------------------------------------------------------------------------------------------
    def _current(self, params: dict) -> bool:
        return self._turn_open and params.get("sessionId") == self.session_id

    def _on_notification(self, method: str, params: dict) -> None:
        if method != "session/update" or not self._current(params):
            return  # updates from an old session or after the turn ended are dropped
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            with self._lock:
                self._text.append(_text_of(u.get("content")))
        elif kind == "tool_call":
            tid = str(u.get("toolCallId", ""))
            title = str(u.get("title") or u.get("kind") or "tool")
            self._tools[tid] = title
            raw = u.get("rawInput") if isinstance(u.get("rawInput"), dict) else {}
            with self._lock:
                self._calls.append({"title": title, "kind": str(u.get("kind") or ""),
                                    "action": str(raw.get("action") or "")})
            self.emit("action", {"name": u.get("kind") or "tool", "label": title})
            self.emit("status", {"text": title})
        elif kind == "tool_call_update":
            tid = str(u.get("toolCallId", ""))
            if u.get("title"):
                self._tools[tid] = str(u["title"])
            if u.get("status") == "failed":
                detail = _text_of(u.get("content")) or "failed"
                self.emit("action_result", {"name": "tool",
                                            "result": f"error: {self._tools.get(tid, 'tool')}: {_short(detail, 160)}"})
        elif kind == "plan":
            steps = [{"id": i + 1, "goal": str(e.get("content", "")),
                      "status": "done" if e.get("status") == "completed" else "pending", "irreversible": False}
                     for i, e in enumerate(u.get("entries") or []) if isinstance(e, dict)]
            self.emit("plan", {"task_id": self.session_id or "", "steps": steps})

    def _on_request(self, method: str, params: dict) -> Any:
        if method == "session/request_permission":
            return self._permission(params)
        raise RPCError(METHOD_NOT_FOUND, f"{method} is not supported by Freefall")

    def _permission(self, params: dict) -> dict:
        cancelled = {"outcome": {"outcome": "cancelled"}}
        options = params.get("options") or []
        if self.confirm_cb is None:
            return choose_option(options, "no")  # nobody to ask: deny
        with self._confirm_lock:  # one card at a time, so one click answers exactly one request
            # After a cancel (Stop, timeout) or outside the current turn, ACP wants "cancelled".
            if self.stop_event.is_set() or not self._current(params):
                return cancelled
            label = permission_label(params)
            tc = params.get("toolCall") or {}
            call = ToolCall(id=str(tc.get("toolCallId", "perm")), name="hermes_permission",
                            arguments=tc.get("rawInput") if isinstance(tc.get("rawInput"), dict) else {})
            self.emit("status", {"text": "Waiting for your OK"})
            try:
                answer = self.confirm_cb(call, label)
            except Exception:  # noqa: BLE001 - a broken card is a "no"
                return cancelled
            if self.stop_event.is_set() or not self._current(params):
                return cancelled
            allowed = answer in ("yes", "always")
            self.emit("action", {"name": "permission", "label": label + ("" if allowed else " (declined)")})
            # "Always" from Freefall's card stays a one-time grant to Hermes: every later request
            # still comes back to the user (Hermes approvals are the user's, per CLAUDE.md).
            return choose_option(options, "yes" if allowed else "no")


def find_hermes() -> str | None:
    import shutil

    return shutil.which("hermes")
