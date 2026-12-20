"""The observe -> think -> act loop."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable

from .actions import Executor, Stopped, UserTookOver
from .config import Config
from .llm import LLM, LLMError, Reply, ToolCall, ToolModeChanged, history_to_prompt_mode
from .screen import Frame, ScreenCapturer, describe_coordinate_space, resolve_coordinate_space
from .tools import ANNOTATION_NAMES, END_TOOL_NAMES, build_system_prompt, tools_for_mode

Emit = Callable[[str, dict], None]
# confirm(call, label) -> "yes" | "no" | "always"
Confirm = Callable[[ToolCall, str], str]

_PLACEHOLDER = {"type": "text", "text": "[older screenshot removed]"}


def describe_call(call: ToolCall) -> str:
    a = call.arguments
    n = call.name

    def xy(xk="x", yk="y"):
        if xk in a and yk in a:
            try:
                return f"({float(a[xk]):g}, {float(a[yk]):g})"
            except (TypeError, ValueError):
                pass
        for k in ("coordinate", "point", "position"):
            if k in a:
                return str(a[k])
        return ""

    if n == "click":
        b = a.get("button", "left")
        return f"{'Right-click' if b == 'right' else 'Click'} {xy()}"
    if n == "double_click":
        return f"Double-click {xy()}"
    if n == "move_mouse":
        return f"Hover {xy()}"
    if n == "drag":
        return f"Drag {xy('from_x', 'from_y')} -> {xy('to_x', 'to_y')}"
    if n == "scroll":
        return f"Scroll {a.get('direction', 'down')} {xy()}"
    if n == "type_text":
        t = str(a.get("text", ""))
        t = t if len(t) <= 40 else t[:37] + "..."
        return f"Type {t!r}" + (" + Enter" if a.get("press_enter") else "")
    if n == "press_keys":
        return f"Press {a.get('keys', '')}"
    if n == "open_app":
        return f"Open {a.get('name', '')}"
    if n == "open_url":
        return f"Go to {a.get('url', '')}"
    if n == "wait":
        return f"Wait {a.get('seconds', 1)}s"
    if n == "point_at":
        return f"Point: {a.get('label', '')}"
    if n == "highlight_box":
        return f"Highlight: {a.get('label', '')}"
    if n == "wait_for_user":
        return "Waiting for you"
    if n == "clear_annotations":
        return "Clear drawings"
    return f"{n}({json.dumps(a)[:60]})"


class Agent:
    def __init__(
        self,
        cfg: Config,
        emit: Emit | None = None,
        before_capture: Callable[[], None] | None = None,
        after_capture: Callable[[], None] | None = None,
        confirm: Confirm | None = None,
        stop_event: threading.Event | None = None,
        llm: LLM | None = None,
    ):
        self.cfg = cfg
        self.emit: Emit = emit or (lambda kind, data: None)
        self.llm = llm or LLM(cfg)
        self.space = resolve_coordinate_space(cfg.model.get("coordinate_space", "auto"), self.llm.model)
        self.capturer = ScreenCapturer(cfg.screen, self.space, before_capture, after_capture)
        self.stop_event = stop_event or threading.Event()
        self.executor = Executor(cfg.agent, self.emit, self.stop_event, self.capturer)
        self.mode = cfg.agent.get("mode", "do")
        self.confirm_cb = confirm
        self.confirm_all = str(cfg.agent.get("confirm", "off")).lower() == "all"
        self.history: list[dict] = []
        self.running = False
        # how the last _run ended: finish | ask_user | answer | max_steps
        self.last_outcome = ""

    # -- public API ------------------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        if mode not in ("do", "guide"):
            raise ValueError("mode must be 'do' or 'guide'")
        self.mode = mode

    def reset(self) -> None:
        if not self.running:
            self.history.clear()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self, user_text: str) -> str:
        """Run one user request to completion. Blocking; call from a worker thread."""
        self.stop_event.clear()
        self.running = True
        final = ""
        reason = "done"
        if self.mode == "do":
            self.emit("control", {"active": True})
        try:
            final = self._run(user_text)
        except Stopped:
            reason = "stopped"
            final = "Stopped."
            self._close_interrupted_turn()
        except UserTookOver:
            reason = "paused"
            final = "You moved the mouse, so I paused. Tell me to continue when you're ready."
            self._close_interrupted_turn()
        except LLMError as e:
            reason = "error"
            final = str(e)
            self._close_interrupted_turn()
            self.emit("error", {"text": final})
        except Exception as e:  # noqa: BLE001 - surface anything unexpected in the UI
            reason = "error"
            final = f"{type(e).__name__}: {e}"
            self._close_interrupted_turn()
            self.emit("error", {"text": final})
        finally:
            self.running = False
            self.emit("control", {"active": False})
            self.emit("done", {"text": final, "reason": reason})
        return final

    def run_step(self, goal: str, max_steps: int | None = None) -> tuple[str, str]:
        """Run one delegated step with a fresh history (used by the screen worker).

        Unlike run(), this emits no control/done events and lets Stopped, UserTookOver and
        LLMError propagate to the caller. Returns (outcome, final_text)."""
        saved_history, saved_mode = self.history, self.mode
        self.history, self.mode = [], "do"
        try:
            # keep the takeover baseline the coordinator set, so a mouse grab between steps is noticed
            text = self._run(goal, max_steps, reset_baseline=False)
            return self.last_outcome, text
        finally:
            self.history, self.mode = saved_history, saved_mode

    # -- internals ---------------------------------------------------------------------
    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise Stopped()

    def _observe(self) -> Frame:
        self._check_stop()
        self.emit("status", {"text": "Looking..."})
        return self.capturer.capture(cursor=self.executor.mouse_position())

    def _image_part(self, frame: Frame) -> dict:
        return {"type": "image_url",
                "image_url": {"url": frame.data_url(int(self.cfg.screen.get("jpeg_quality", 75)))}}

    def _system(self, frame: Frame, tools: list[dict]) -> dict:
        w, h = frame.image.size
        text = build_system_prompt(
            self.mode, (w, h), describe_coordinate_space(self.space, w, h), self.llm.tool_mode, tools,
            cursor=bool(self.cfg.screen.get("draw_cursor", True)),
        )
        return {"role": "system", "content": text}

    def _trim(self) -> None:
        keep = max(1, int(self.cfg.screen.get("keep_screenshots", 2)))
        seen = 0
        for msg in reversed(self.history):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for i, part in enumerate(content):
                if part.get("type") == "image_url":
                    seen += 1
                    if seen > keep:
                        content[i] = _PLACEHOLDER
        if len(self.history) > 80:
            cut = len(self.history) - 60
            while cut < len(self.history) and self.history[cut].get("role") != "user":
                cut += 1
            self.history = self.history[cut:]

    def _complete(self, frame: Frame, tools: list[dict]) -> Reply:
        self._trim()
        for _ in range(2):
            try:
                return self.llm.complete([self._system(frame, tools)] + self.history, tools)
            except ToolModeChanged:
                self.emit("status", {"text": "Model has no native tool support; using JSON mode"})
                self.history = history_to_prompt_mode(self.history)
        raise LLMError("model rejected the request twice")

    def _close_interrupted_turn(self) -> None:
        if self.history and self.history[-1].get("role") in ("user", "tool"):
            self.history.append({"role": "assistant", "content": "(Interrupted by the user.)"})

    def _confirm(self, call: ToolCall, label: str) -> bool:
        if not self.confirm_all or call.name in ANNOTATION_NAMES or self.confirm_cb is None:
            return True
        if call.name in ("wait", "wait_for_user"):
            return True
        answer = self.confirm_cb(call, label)
        if answer == "always":
            self.confirm_all = False
            return True
        return answer == "yes"

    def _run(self, user_text: str, max_steps: int | None = None, reset_baseline: bool = True) -> str:
        tools = tools_for_mode(self.mode)
        known = {t["function"]["name"] for t in tools}
        self.executor.watch_mouse = bool(self.cfg.agent.get("pause_on_user_mouse", True)) and self.mode == "do"
        if reset_baseline:
            self.executor.reset_baseline()
        max_steps = int(max_steps or self.cfg.agent.get("max_steps", 40))
        settle = float(self.cfg.agent.get("settle_delay", 0.35))

        self.last_outcome = ""
        frame = self._observe()
        self.history.append({"role": "user", "content": [
            {"type": "text", "text": user_text},
            self._image_part(frame),
        ]})

        for step in range(1, max_steps + 1):
            self.emit("status", {"text": "Thinking...", "step": step})
            reply = self._complete(frame, tools)
            self._check_stop()
            self.history.append(reply.message)
            if reply.text:
                self.emit("assistant", {"text": reply.text})
            if not reply.tool_calls:
                self.last_outcome = "answer"
                return reply.text

            results: dict[str, str] = {}
            end_message: str | None = None
            end_name = ""
            try:
                for call in reply.tool_calls:
                    if call.name in END_TOOL_NAMES:
                        end_message = str(call.arguments.get("message") or call.arguments.get("question")
                                          or reply.text or "Done.")
                        end_name = call.name
                        results[call.id] = "ok"
                        break
                    if call.name not in known:
                        results[call.id] = f"error: {call.name} is not available in {self.mode} mode"
                        continue
                    label = describe_call(call)
                    if not self._confirm(call, label):
                        results[call.id] = "the user declined this action"
                        self.emit("action", {"name": call.name, "label": label + " (declined)"})
                        continue
                    self.executor.precheck(call.name)
                    self.emit("action", {"name": call.name, "label": label})
                    self.emit("status", {"text": label})
                    try:
                        result = self.executor.run(call.name, call.arguments, frame)
                    except (Stopped, UserTookOver):
                        raise
                    except Exception as e:  # noqa: BLE001 - report tool errors to the model
                        result = f"error: {e}"
                    results[call.id] = result
                    if result.startswith("error"):
                        self.emit("action_result", {"name": call.name, "result": result})
                        break  # let the model see the error before doing more
            finally:
                self._append_results(reply, results)

            if end_message is not None:
                self.last_outcome = end_name
                if end_message != reply.text:
                    self.emit("assistant", {"text": end_message})
                return end_message

            self.executor.sleep(settle)
            frame = self._observe()
            self.history.append({"role": "user", "content": [
                {"type": "text", "text": "Here is the screen now." if reply.native else
                 "Results:\n" + "\n".join(f"- {c.name}: {results.get(c.id, 'not executed')}"
                                          for c in reply.tool_calls) + "\nHere is the screen now."},
                self._image_part(frame),
            ]})

        self.last_outcome = "max_steps"
        msg = f"I stopped after {max_steps} steps without finishing. Tell me how to continue."
        self.emit("assistant", {"text": msg})
        return msg

    def _append_results(self, reply: Reply, results: dict[str, str]) -> None:
        if not reply.native:
            return  # results go into the next user message instead
        for call in reply.tool_calls:
            self.history.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": results.get(call.id, "not executed"),
            })

    # -- diagnostics -------------------------------------------------------------------
    def info(self) -> dict[str, Any]:
        return {
            "base_url": self.llm.base_url,
            "model": self.llm.model,
            "coordinate_space": self.space,
            "tool_mode": self.llm.tool_mode,
            "mode": self.mode,
        }
