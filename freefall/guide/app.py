"""`freefall guide`: show the click-through overlay and draw what the Hermes plugin asks for."""

from __future__ import annotations

import signal
import sys
import threading
from typing import Callable

from .protocol import GuideError, GuideState, parse
from .server import GuideServer


class GuideController:
    """Validates requests (any thread) and hands drawing to a callback that runs on the UI thread."""

    def __init__(self, draw: Callable[[str, object], None]):
        self.state = GuideState()
        self.draw = draw  # draw(op, annotation_or_None)
        self._lock = threading.Lock()

    def handle(self, msg: object) -> dict:
        try:
            req = parse(msg)
        except GuideError as exc:
            return {"ok": False, "error": str(exc)}
        with self._lock:  # draw in the same order the state changes
            reply = self.state.apply(req)
            if req.op == "clear":
                self.draw("clear", None)
            elif req.mark is not None:
                self.draw("mark", req.mark.annotation())
        return reply


def run_guide_overlay(socket_path: str | None = None) -> int:
    from PySide6.QtCore import QObject, Signal, Slot
    from PySide6.QtWidgets import QApplication

    from ..ui.overlay import Overlay

    app = QApplication.instance() or QApplication(sys.argv)
    overlay = Overlay(app.primaryScreen(), stop_hint="Freefall Guide: Ctrl+C in the terminal to quit")

    class Bridge(QObject):
        """Lives on the main thread; server threads emit, Qt queues the slot onto the UI thread."""

        drawn = Signal(str, object)

        @Slot(str, object)
        def on_draw(self, op: str, annotation: object) -> None:
            if op == "clear":
                overlay.clear_annotations()
            else:
                overlay.add_annotation(annotation)

    bridge = Bridge()
    bridge.drawn.connect(bridge.on_draw)
    controller = GuideController(lambda op, a: bridge.drawn.emit(op, a))
    server = GuideServer(controller.handle, socket_path)
    try:
        server.start()
    except (RuntimeError, OSError) as exc:
        print(f"freefall guide: {exc}", file=sys.stderr)
        return 1
    overlay.show()
    print(f"Freefall Guide overlay is running. Hermes's freefall-guide plugin draws through {server.path}.")
    print("It only draws: it never clicks, types or moves the mouse. Press Ctrl+C to quit.")
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    from PySide6.QtCore import QTimer

    tick = QTimer()  # lets Python see Ctrl+C while Qt runs
    tick.start(200)
    tick.timeout.connect(lambda: None)
    try:
        return app.exec()
    finally:
        server.stop()
