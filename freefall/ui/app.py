"""Qt application: wires the panel, overlay, agent thread, voice and hotkeys."""

from __future__ import annotations

import sys
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication

from ..engines import make_engine
from ..config import Config
from ..llm import ToolCall
from . import native
from .overlay import Overlay
from .panel import Panel


def pretty_hotkey(spec: str) -> str:
    names = {"<ctrl>": "Ctrl", "<alt>": "Option" if sys.platform == "darwin" else "Alt",
             "<shift>": "Shift", "<cmd>": "Cmd", "<space>": "Space", "<esc>": "Esc"}
    return "+".join(names.get(p, p.strip("<>").capitalize()) for p in spec.split("+"))


class Bridge(QObject):
    """Signals that carry events from worker threads to the Qt main thread."""

    event = Signal(str, object)
    hide_ui = Signal()
    show_ui = Signal()
    confirm = Signal(str)
    transcript = Signal(str)
    voice_error = Signal(str)
    summon = Signal()
    stop = Signal()


class FreefallApp(QObject):
    def __init__(self, cfg: Config):
        super().__init__()
        self.cfg = cfg
        self.bridge = Bridge()
        self._hidden_ev = threading.Event()
        self._confirm_ev = threading.Event()
        self._confirm_answer = "no"
        self.worker: threading.Thread | None = None

        self.agent = make_engine(
            cfg,
            emit=lambda kind, data: self.bridge.event.emit(kind, data),
            before_capture=self._before_capture,
            after_capture=self._after_capture,
            confirm=self._confirm_from_worker,
        )
        info = self.agent.info()
        provider = cfg.model.get("provider", "")
        self.stop_hint = pretty_hotkey(cfg.hotkeys.get("stop", "")) if cfg.hotkeys.get("enabled", True) else ""

        # voice -------------------------------------------------------------------------------------
        from ..voice import Transcriber

        self.transcriber = Transcriber(cfg.voice)
        self.voice_problem = self.transcriber.check()
        self.recorder = None
        if not self.voice_problem:
            self.transcriber.preload()

        # windows ----------------------------------------------------------------------------------------
        self.panel = Panel(
            subtitle=("Hermes Agent · ACP" if info.get("engine") == "hermes"
                      else f"{info['model']} · {provider} · {info['coordinate_space']}"),
            mode=self.agent.mode,
            stop_hint=self.stop_hint or "Esc",
            mic_tooltip=self.voice_problem,
        )
        self.overlay: Overlay | None = None
        if native.translucency_supported():
            self.overlay = Overlay(self._target_screen(), stop_hint=self.stop_hint)
        else:
            self.panel.add_message(
                "note", "No compositor detected, so on-screen drawings are off (the agent still works)."
            )
        self._place_panel()
        self.panel.show()
        if self.overlay:
            self.overlay.show()
            native.mac_float_everywhere(self.overlay, level=25)
        native.mac_float_everywhere(self.panel, level=24)

        # keep our own windows out of the screenshots
        excluded = all(native.exclude_from_capture(w) for w in self._own_windows())
        policy = str(cfg.screen.get("hide_ui_during_capture", "auto")).lower()
        self.hide_during_capture = policy == "always" or (policy == "auto" and not excluded)

        self.focus = native.FocusTracker()
        self._focus_timer = QTimer(self)
        self._focus_timer.setInterval(400)
        self._focus_timer.timeout.connect(self.focus.poll)
        self._focus_timer.start()

        # wiring -----------------------------------------------------------------------------------------
        b = self.bridge
        b.event.connect(self._on_event)
        b.hide_ui.connect(self._hide_ui)
        b.show_ui.connect(self._show_ui)
        b.confirm.connect(self.panel.ask_confirm)
        b.transcript.connect(self._on_transcript)
        b.voice_error.connect(lambda t: (self.panel.add_message("error", t), self.panel.set_status("Ready")))
        b.summon.connect(self._summon)
        b.stop.connect(self.stop)
        p = self.panel
        p.submitted.connect(self.submit)
        p.stop_clicked.connect(self.stop)
        p.mic_clicked.connect(self.toggle_mic)
        p.mode_changed.connect(self._set_mode)
        p.reset_clicked.connect(self._reset)
        p.confirm_answered.connect(self._on_confirm_answer)
        QApplication.instance().aboutToQuit.connect(self._shutdown)

        self.hotkeys = None
        if cfg.hotkeys.get("enabled", True):
            self._start_hotkeys()

    # -- geometry ------------------------------------------------------------------------------------------
    def _target_screen(self):
        """The QScreen that matches the monitor the agent captures."""
        app = QApplication.instance()
        try:
            mon = self.agent.capturer.monitor()  # no capturer (Hermes engine): primary screen
        except Exception:
            return app.primaryScreen()
        best, best_d = app.primaryScreen(), float("inf")
        for s in app.screens():
            g, r = s.geometry(), s.devicePixelRatio()
            for scale in (1.0, r):
                d = (abs(g.x() * scale - mon["left"]) + abs(g.y() * scale - mon["top"])
                     + abs(g.width() * scale - mon["width"]) + abs(g.height() * scale - mon["height"]))
                if d < best_d:
                    best, best_d = s, d
        return best

    def _place_panel(self) -> None:
        g = self._target_screen().availableGeometry()
        self.panel.move(g.right() - self.panel.width() - 24, g.top() + 48)

    def _own_windows(self):
        return [w for w in (self.panel, self.overlay) if w is not None]

    # -- capture hiding (called from the worker thread) -----------------------------------------------------
    def _before_capture(self) -> None:
        if not self.hide_during_capture:
            return
        self._hidden_ev.clear()
        self.bridge.hide_ui.emit()
        self._hidden_ev.wait(1.0)
        time.sleep(0.08)  # give the compositor a frame

    def _after_capture(self) -> None:
        if self.hide_during_capture:
            self.bridge.show_ui.emit()

    @Slot()
    def _hide_ui(self) -> None:
        for w in self._own_windows():
            if sys.platform.startswith("linux"):
                w.hide()
            else:
                w.setWindowOpacity(0.0)
        QApplication.processEvents()
        self._hidden_ev.set()

    @Slot()
    def _show_ui(self) -> None:
        for w in self._own_windows():
            if sys.platform.startswith("linux"):
                w.show()
            else:
                w.setWindowOpacity(1.0)

    # -- confirmation (worker thread waits on the UI) ----------------------------------------------------------
    def _confirm_from_worker(self, call: ToolCall, label: str) -> str:
        self._confirm_ev.clear()
        self._confirm_answer = "no"
        self.bridge.confirm.emit(label)
        while not self._confirm_ev.wait(0.1):
            if self.agent.stop_event.is_set():
                return "no"
        return self._confirm_answer

    def _on_confirm_answer(self, ans: str) -> None:
        self._confirm_answer = ans
        self._confirm_ev.set()

    # -- agent control ----------------------------------------------------------------------------------------
    def submit(self, text: str) -> None:
        if self.worker and self.worker.is_alive():
            return
        from ..voice import stop_speaking

        stop_speaking()
        self.panel.add_message("user", text)
        self.panel.set_running(True)
        if self.overlay:
            self.overlay.clear_annotations()
        # give keyboard focus back to the app the user was working in
        self.focus.restore()
        self.worker = threading.Thread(target=self.agent.run, args=(text,), daemon=True)
        self.worker.start()

    def stop(self) -> None:
        if self.agent.running:
            self.agent.stop()
            self.panel.set_status("Stopping…")
            self._on_confirm_answer("no")

    def _set_mode(self, mode: str) -> None:
        self.agent.set_mode(mode)
        self.panel.add_message("note", "Guide mode: I'll point, you click." if mode == "guide"
                               else "Do mode: I'll operate the computer.")

    def _reset(self) -> None:
        self.agent.reset()
        self.panel.clear_log()
        if self.overlay:
            self.overlay.clear_annotations()
        self.panel.add_message("note", "New conversation.")

    @Slot(str, object)
    def _on_event(self, kind: str, data: dict) -> None:
        p = self.panel
        if kind == "status":
            text = data.get("text", "")
            if data.get("step"):
                text = f"{text}  (step {data['step']})"
            p.set_status(text)
        elif kind == "assistant":
            p.add_message("assistant", data["text"])
            if self.cfg.voice.get("speak"):
                from ..voice import speak

                speak(data["text"])
        elif kind == "action":
            p.add_message("action", data["label"])
        elif kind == "action_result":
            p.add_message("error", data["result"])
        elif kind == "error":
            p.add_message("error", data["text"])
        elif kind == "control" and self.overlay:
            self.overlay.set_control(bool(data.get("active")))
        elif kind == "annotate" and self.overlay:
            self.overlay.add_annotation(data)
        elif kind == "clear_annotations" and self.overlay:
            self.overlay.clear_annotations()
        elif kind == "ripple" and self.overlay:
            self.overlay.ripple(data)
        elif kind == "plan":  # coordinator mode
            p.add_message("note", "Plan:\n" + "\n".join(
                f"{'✓' if st['status'] == 'done' else '•'} {st['goal']}" + (" (asks first)" if st.get("irreversible") else "")
                for st in data.get("steps", [])))
        elif kind == "step":
            p.add_message("action", f"Step {data['id']}: {data['goal']}")
        elif kind == "verdict" and not data.get("passed"):
            p.add_message("note", f"Step {data['id']} didn't check out: {data.get('reason', '')}")
        elif kind == "done":
            if data.get("reason") in ("stopped", "paused"):
                p.add_message("note", data.get("text", ""))
            p.set_running(False)

    # -- voice --------------------------------------------------------------------------------------------------
    def toggle_mic(self) -> None:
        if self.voice_problem:
            self.panel.add_message("note", self.voice_problem)
            return
        from ..voice import Recorder, stop_speaking

        if self.recorder and self.recorder.recording:
            audio = self.recorder.stop()
            self.panel.set_recording(False)
            self.panel.set_status("Transcribing…")
            threading.Thread(target=self._transcribe, args=(audio,), daemon=True).start()
            return
        if self.agent.running:
            return
        stop_speaking()
        try:
            self.recorder = self.recorder or Recorder()
            self.recorder.start()
            self.panel.set_recording(True)
        except Exception as e:  # noqa: BLE001
            self.panel.add_message("error", f"Microphone error: {e}")

    def _transcribe(self, audio) -> None:
        try:
            text = self.transcriber.transcribe(audio)
            self.bridge.transcript.emit(text)
        except Exception as e:  # noqa: BLE001
            self.bridge.voice_error.emit(f"Speech recognition failed: {e}")

    def _on_transcript(self, text: str) -> None:
        self.panel.set_status("Ready")
        if text:
            self.submit(text)
        else:
            self.panel.add_message("note", "I didn't catch that.")

    # -- hotkeys -------------------------------------------------------------------------------------------------
    def _start_hotkeys(self) -> None:
        try:
            from pynput import keyboard

            def guarded(signal):
                def fire():
                    ex = self.agent.executor
                    if ex is None or not ex.busy:  # ignore our own synthetic key presses
                        signal.emit()
                return fire

            mapping = {}
            if self.cfg.hotkeys.get("summon"):
                mapping[self.cfg.hotkeys["summon"]] = guarded(self.bridge.summon)
            if self.cfg.hotkeys.get("stop"):
                mapping[self.cfg.hotkeys["stop"]] = guarded(self.bridge.stop)
            self.hotkeys = keyboard.GlobalHotKeys(mapping)
            self.hotkeys.daemon = True
            self.hotkeys.start()
        except Exception as e:  # noqa: BLE001
            self.panel.add_message("note", f"Global hotkeys unavailable ({e}). Use the panel instead.")

    def _summon(self) -> None:
        if self.agent.running:
            self.stop()
            return
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()
        if not self.voice_problem:
            self.toggle_mic()
        else:
            self.panel.input.setFocus()

    def _shutdown(self) -> None:
        self.agent.stop()
        if hasattr(self.agent, "close"):
            self.agent.close()  # end the Hermes process we started
        if self.hotkeys:
            try:
                self.hotkeys.stop()
            except Exception:
                pass


def run_gui(cfg: Config) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Freefall")
    app.setQuitOnLastWindowClosed(True)
    ff = FreefallApp(cfg)
    app._freefall = ff  # keep a reference
    return app.exec()
