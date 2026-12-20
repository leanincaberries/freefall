"""Executes tool calls on the real desktop (mouse, keyboard, apps, overlay)."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Any, Callable

from .screen import Frame, ScreenCapturer, fingerprint_distance

Emit = Callable[[str, dict], None]


def import_pyautogui():
    """Import pyautogui without letting it kill the process on Linux.

    pyautogui imports MouseInfo, which calls sys.exit() when tkinter is
    missing (common on Linux). We never use MouseInfo, so stub it out.
    """
    if sys.platform.startswith("linux") and "mouseinfo" not in sys.modules:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            import types

            sys.modules["mouseinfo"] = types.ModuleType("mouseinfo")
    import pyautogui

    return pyautogui


class Stopped(Exception):
    """The user stopped the agent."""


class UserTookOver(Exception):
    """The user moved the mouse while the agent was in control."""


_ALIASES = {
    "control": "ctrl", "ctl": "ctrl",
    "opt": "alt", "option": "alt",
    "return": "enter", "escape": "esc",
    "del": "delete", "bksp": "backspace", "back": "backspace",
    "pgup": "pageup", "page_up": "pageup", "pgdn": "pagedown", "page_down": "pagedown",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
    "arrow_up": "up", "arrow_down": "down", "arrow_left": "left", "arrow_right": "right",
    "spacebar": "space", "caps": "capslock", "caps_lock": "capslock", "ins": "insert",
    "plus": "+", "minus": "-", "equals": "=", "period": ".", "comma": ",",
    "prtsc": "printscreen", "print_screen": "printscreen",
}
_META = {"cmd", "command", "meta", "super", "win", "windows", "os"}


def normalise_keys(keys: Any) -> list[str]:
    """'Cmd+Shift+T' / ['ctrl','c'] / 'ctrl c' -> pyautogui key names."""
    if isinstance(keys, (list, tuple)):
        parts = [str(k) for k in keys]
    else:
        s = str(keys).strip()
        if s.endswith("++"):  # e.g. "ctrl++"
            parts = s[:-2].split("+") + ["+"]
        elif "+" in s and len(s) > 1:
            parts = s.split("+")
        else:
            parts = s.split() if " " in s else [s]
    out = []
    for p in parts:
        k = p.strip().lower()
        if not k:
            continue
        k = _ALIASES.get(k, k)
        if k in _META:
            if sys.platform == "darwin":
                k = "command"
            elif k in ("cmd", "command"):
                k = "ctrl"  # a model saying cmd on Windows/Linux means the primary modifier
            else:
                k = "win" if sys.platform == "win32" else "winleft"
        elif k == "alt" and sys.platform == "darwin":
            k = "option"
        out.append(k)
    return out


def _num(v: Any) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    return float(str(v).strip().strip("()[]"))


# Keys models use for a point or box. Qwen-VL grounding writes point_2d / bbox_2d.
_XY_KEYS = ("coordinate", "coordinates", "point", "point_2d", "position", "coords", "xy", "center",
            "location", "start_box", "bbox_2d", "bbox", "box")


def _xy_from(v: Any) -> tuple[float, float] | None:
    if isinstance(v, dict) and "x" in v and "y" in v:
        return _num(v["x"]), _num(v["y"])
    if isinstance(v, str):
        v = [p for p in v.replace("(", " ").replace(")", " ").replace("[", " ").replace("]", " ")
             .replace(",", " ").split() if p]
    if isinstance(v, (list, tuple)) and len(v) == 1 and isinstance(v[0], (list, tuple, dict)):
        return _xy_from(v[0])  # [[x, y]] or [{"x": .., "y": ..}]
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        if len(v) == 4:  # a box: use its centre
            return (_num(v[0]) + _num(v[2])) / 2, (_num(v[1]) + _num(v[3])) / 2
        return _num(v[0]), _num(v[1])
    return None


def get_xy(args: dict, xk: str = "x", yk: str = "y") -> tuple[float, float]:
    if xk in args and yk in args:
        return _num(args[xk]), _num(args[yk])
    for key in _XY_KEYS:
        if key in args:
            try:
                xy = _xy_from(args[key])
            except (TypeError, ValueError):
                xy = None
            if xy is not None:
                return xy
    shown = str(args)
    raise ValueError(f"missing coordinates (expected {xk}, {yk}); got {shown[:120]}")


class Executor:
    def __init__(
        self,
        agent_cfg: dict,
        emit: Emit,
        stop_event: threading.Event,
        capturer: ScreenCapturer,
    ):
        pyautogui = import_pyautogui()
        self.pg = pyautogui
        pyautogui.FAILSAFE = True  # slam the mouse into a screen corner to abort
        pyautogui.PAUSE = float(agent_cfg.get("action_delay", 0.05))
        self.cfg = agent_cfg
        self.emit = emit
        self.stop = stop_event
        self.capturer = capturer
        self.watch_mouse = bool(agent_cfg.get("pause_on_user_mouse", True))
        self._baseline: tuple[int, int] | None = None
        self.busy = False  # True while we are injecting input (hotkey listener ignores it)

    # -- supervision ---------------------------------------------------------------
    def mouse_position(self) -> tuple[int, int]:
        p = self.pg.position()
        return int(p[0]), int(p[1])

    def reset_baseline(self) -> None:
        self._baseline = self.mouse_position()

    def _check(self, watch: bool) -> None:
        if self.stop.is_set():
            raise Stopped()
        if watch and self.watch_mouse and self._baseline is not None:
            x, y = self.mouse_position()
            if math.dist((x, y), self._baseline) > 30:
                raise UserTookOver()

    def sleep(self, seconds: float) -> None:
        self._sleep(seconds)

    def _sleep(self, seconds: float) -> None:
        end = time.time() + max(0.0, seconds)
        while time.time() < end:
            if self.stop.is_set():
                raise Stopped()
            time.sleep(min(0.1, end - time.time()) if end > time.time() else 0)

    # -- dispatch ----------------------------------------------------------------------
    INPUT_TOOLS = {"click", "double_click", "move_mouse", "drag", "scroll", "type_text", "press_keys"}

    def precheck(self, name: str) -> None:
        """Raise Stopped/UserTookOver before an action is announced or run."""
        self._check(watch=name in self.INPUT_TOOLS)

    def run(self, name: str, args: dict, frame: Frame) -> str:
        fn = getattr(self, f"do_{name}", None)
        if fn is None:
            return f"error: unknown tool {name!r}"
        input_tool = name in self.INPUT_TOOLS
        self._check(watch=input_tool)
        self.busy = input_tool
        try:
            result = fn(args, frame)
        except self.pg.FailSafeException as e:
            raise Stopped() from e
        finally:
            self.busy = False
            if input_tool:
                self._baseline = self.mouse_position()
        return result

    def _visual(self, kind: str, frame: Frame, sx: int, sy: int) -> None:
        fx, fy = frame.screen_to_fraction(sx, sy)
        self.emit("ripple", {"kind": kind, "fx": fx, "fy": fy})

    # -- mouse ---------------------------------------------------------------------------
    def do_click(self, args: dict, frame: Frame) -> str:
        sx, sy = frame.to_screen(*get_xy(args))
        button = str(args.get("button", "left")).lower()
        if button not in ("left", "right", "middle"):
            button = "left"
        clicks = int(args.get("clicks", 1) or 1)
        self._visual("click", frame, sx, sy)
        self.pg.click(sx, sy, clicks=clicks, interval=0.06, button=button)
        return f"{button}-clicked at screen ({sx}, {sy})"

    def do_double_click(self, args: dict, frame: Frame) -> str:
        sx, sy = frame.to_screen(*get_xy(args))
        self._visual("click", frame, sx, sy)
        self.pg.doubleClick(sx, sy)
        return f"double-clicked at screen ({sx}, {sy})"

    def do_move_mouse(self, args: dict, frame: Frame) -> str:
        sx, sy = frame.to_screen(*get_xy(args))
        self.pg.moveTo(sx, sy, duration=0.1)
        return f"mouse at screen ({sx}, {sy})"

    def do_drag(self, args: dict, frame: Frame) -> str:
        if "from_x" in args:
            a = get_xy(args, "from_x", "from_y")
            b = get_xy(args, "to_x", "to_y")
        elif "x1" in args:
            a = get_xy(args, "x1", "y1")
            b = get_xy(args, "x2", "y2")
        else:
            a = get_xy({"point": args.get("start") or args.get("from")})
            b = get_xy({"point": args.get("end") or args.get("to")})
        (ax, ay), (bx, by) = frame.to_screen(*a), frame.to_screen(*b)
        self._visual("click", frame, ax, ay)
        self.pg.moveTo(ax, ay)
        self.pg.mouseDown(button="left")
        try:
            self.pg.moveTo(bx, by, duration=0.35)
        finally:
            self.pg.mouseUp(button="left")
        return f"dragged from ({ax}, {ay}) to ({bx}, {by})"

    def do_scroll(self, args: dict, frame: Frame) -> str:
        try:
            sx, sy = frame.to_screen(*get_xy(args))
        except ValueError:
            sx, sy = self.mouse_position()
        direction = str(args.get("direction", "down")).lower()
        amount = max(1, min(int(_num(args.get("amount", 5) or 5)), 30))
        self.pg.moveTo(sx, sy)
        # normalise "notches" across platforms
        if sys.platform == "win32":
            units = amount * 120
        elif sys.platform == "darwin":
            units = amount * 3
        else:
            units = amount
        if direction in ("up", "down"):
            self.pg.scroll(units if direction == "up" else -units, x=sx, y=sy)
        elif sys.platform == "win32":
            # pyautogui's hscroll is vertical on Windows; Shift+wheel scrolls sideways
            self.pg.keyDown("shift")
            try:
                self.pg.scroll(-units if direction == "right" else units, x=sx, y=sy)
            finally:
                self.pg.keyUp("shift")
        else:
            self.pg.hscroll(units if direction == "right" else -units, x=sx, y=sy)
        return f"scrolled {direction} {amount} at ({sx}, {sy})"

    # -- keyboard ------------------------------------------------------------------------
    def do_type_text(self, args: dict, frame: Frame) -> str:
        text = str(args.get("text", ""))
        mode = str(self.cfg.get("type_via_clipboard", "auto")).lower()
        use_clip = mode == "always" or (mode == "auto" and (not text.isascii() or len(text) > 60))
        typed = False
        if use_clip:
            typed = self._paste(text)
        if not typed:
            self.pg.write(text, interval=0.004)
        if args.get("press_enter"):
            self.pg.press("enter")
        shown = text if len(text) <= 40 else text[:37] + "..."
        return f"typed {shown!r}" + (" + enter" if args.get("press_enter") else "")

    def _paste(self, text: str) -> bool:
        try:
            import pyperclip

            try:
                old = pyperclip.paste()
            except Exception:
                old = None
            pyperclip.copy(text)
            self.pg.hotkey("command" if sys.platform == "darwin" else "ctrl", "v", interval=0.03)
            time.sleep(0.15)
            if old is not None:
                pyperclip.copy(old)
            return True
        except Exception:
            return False

    def do_press_keys(self, args: dict, frame: Frame) -> str:
        keys = normalise_keys(args.get("keys") or args.get("key") or args.get("combo") or "")
        if not keys:
            return "error: no keys given"
        bad = [k for k in keys if k not in self.pg.KEYBOARD_KEYS and len(k) != 1]
        if bad:
            return f"error: unknown key(s) {bad}"
        if len(keys) == 1:
            self.pg.press(keys[0])
        else:
            self.pg.hotkey(*keys, interval=0.03)
        return "pressed " + "+".join(keys)

    # -- apps / web --------------------------------------------------------------------------
    def do_open_app(self, args: dict, frame: Frame) -> str:
        name = str(args.get("name", "")).strip()
        if not name:
            return "error: no app name"
        try:
            if sys.platform == "darwin":
                r = subprocess.run(["open", "-a", name], capture_output=True, text=True, timeout=15)
                if r.returncode != 0:
                    return f"error: could not open {name!r}: {r.stderr.strip()}"
            elif sys.platform == "win32":
                try:
                    os.startfile(name)  # type: ignore[attr-defined]
                except OSError:
                    # fall back to the Start menu search
                    self.pg.press("win")
                    self._sleep(0.5)
                    self.pg.write(name, interval=0.01)
                    self._sleep(0.7)
                    self.pg.press("enter")
            else:
                exe = shutil.which(name) or shutil.which(name.lower()) or shutil.which(name.lower().replace(" ", "-"))
                if exe:
                    subprocess.Popen([exe], start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                elif shutil.which("gtk-launch"):
                    r = subprocess.run(["gtk-launch", name.lower()], capture_output=True, text=True, timeout=15)
                    if r.returncode != 0:
                        return f"error: could not find app {name!r}; try another way"
                else:
                    return f"error: could not find app {name!r}; try another way"
        except Exception as e:  # noqa: BLE001
            return f"error: {e}"
        self._sleep(1.0)
        return f"opened {name}"

    def do_open_url(self, args: dict, frame: Frame) -> str:
        url = str(args.get("url", "")).strip()
        if not url:
            return "error: no url"
        if "://" not in url:
            url = "https://" + url
        webbrowser.open(url)
        self._sleep(1.0)
        return f"opened {url}"

    def do_wait(self, args: dict, frame: Frame) -> str:
        seconds = min(max(_num(args.get("seconds", 1) or 1), 0.1), 30)
        self._sleep(seconds)
        return f"waited {seconds:g}s"

    # -- annotations ---------------------------------------------------------------------------
    def do_point_at(self, args: dict, frame: Frame) -> str:
        fx, fy = frame.to_fraction(*get_xy(args))
        label = str(args.get("label", ""))[:80]
        self.emit("annotate", {"shape": "point", "fx": fx, "fy": fy, "label": label})
        return f"pointing at ({fx:.3f}, {fy:.3f}) of the screen"

    def do_highlight_box(self, args: dict, frame: Frame) -> str:
        if "x1" in args:
            a, b = get_xy(args, "x1", "y1"), get_xy(args, "x2", "y2")
        else:
            box = args.get("box") or args.get("bbox") or []
            a, b = (box[0], box[1]), (box[2], box[3])
        f1, f2 = frame.to_fraction(*a), frame.to_fraction(*b)
        self.emit("annotate", {
            "shape": "box",
            "fx1": min(f1[0], f2[0]), "fy1": min(f1[1], f2[1]),
            "fx2": max(f1[0], f2[0]), "fy2": max(f1[1], f2[1]),
            "label": str(args.get("label", ""))[:80],
        })
        return "box drawn"

    def do_clear_annotations(self, args: dict, frame: Frame) -> str:
        self.emit("clear_annotations", {})
        return "cleared"

    def do_wait_for_user(self, args: dict, frame: Frame) -> str:
        timeout = min(max(_num(args.get("timeout", 60) or 60), 3), 300)
        start = time.time()
        base = self.capturer.fingerprint()
        self.emit("status", {"text": "Your turn: waiting for you to act..."})
        while time.time() - start < timeout:
            self._sleep(0.5)
            cur = self.capturer.fingerprint()
            if fingerprint_distance(base, cur) > 1.5:
                # let the UI settle, then hand back
                self._sleep(0.8)
                return "the screen changed (the user acted)"
        return f"no change after {timeout:g}s"
