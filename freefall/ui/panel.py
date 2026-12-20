"""The floating control panel: chat, mode switch, mic, stop."""

from __future__ import annotations

import html
import sys

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QApplication,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

MONO = "Menlo" if sys.platform == "darwin" else ("Consolas" if sys.platform == "win32" else "DejaVu Sans Mono")

STYLE = f"""
QWidget {{ color: #E8EAF0; font-size: 13px; }}
QLabel#title {{ font-size: 14px; font-weight: 600; }}
QLabel#sub {{ color: #8C93A3; font-size: 11px; }}
QLabel#status {{ color: #8C93A3; font-size: 11px; }}
QLabel#user {{ background: #2E3A6B; border-radius: 12px; padding: 8px 11px; }}
QLabel#assistant {{ padding: 2px 2px; }}
QLabel#action {{ color: #8FA0BE; font-family: "{MONO}"; font-size: 11px; padding: 0 2px; }}
QLabel#note {{ color: #8C93A3; font-size: 11px; font-style: italic; padding: 0 2px; }}
QLabel#error {{ color: #FF9C94; font-size: 12px; padding: 0 2px; }}
QLabel#hint {{ color: #6F7686; font-size: 12px; padding: 12px 6px; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: rgba(255,255,255,0.14); border-radius: 3px; min-height: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QLineEdit {{
  background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.10);
  border-radius: 10px; padding: 8px 10px; selection-background-color: #4A5FC1;
}}
QLineEdit:focus {{ border: 1px solid #7C9CFF; }}
QPushButton {{
  background: rgba(255,255,255,0.07); border: none; border-radius: 9px;
  padding: 6px 10px; color: #E8EAF0;
}}
QPushButton:hover {{ background: rgba(255,255,255,0.13); }}
QPushButton:disabled {{ color: #5E6472; }}
QPushButton#send {{ background: #7C9CFF; color: #0B1030; font-weight: 600; }}
QPushButton#send:hover {{ background: #95AFFF; }}
QPushButton#send[running="true"] {{ background: #E5484D; color: white; }}
QPushButton#mic[recording="true"] {{ background: #E5484D; color: white; }}
QPushButton#seg {{ background: transparent; color: #9AA1B2; padding: 4px 10px; border-radius: 7px; }}
QPushButton#seg:checked {{ background: rgba(124,156,255,0.22); color: #DCE4FF; }}
QPushButton#icon {{ background: transparent; color: #9AA1B2; padding: 2px 6px; font-size: 14px; }}
QPushButton#icon:hover {{ color: #FFFFFF; background: rgba(255,255,255,0.08); }}
QFrame#segbox {{ background: rgba(255,255,255,0.05); border-radius: 9px; }}
QFrame#confirm {{ background: rgba(255,196,0,0.10); border: 1px solid rgba(255,196,0,0.35); border-radius: 10px; }}
"""


class Panel(QWidget):
    submitted = Signal(str)
    stop_clicked = Signal()
    mic_clicked = Signal()
    mode_changed = Signal(str)
    reset_clicked = Signal()
    confirm_answered = Signal(str)  # yes | no | always

    W, H = 380, 540

    def __init__(self, subtitle: str, mode: str, stop_hint: str, mic_tooltip: str | None):
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Window,
        )
        self.setWindowTitle("Freefall")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setStyleSheet(STYLE)
        self.resize(self.W, self.H)
        self._drag: QPoint | None = None
        self._running = False
        self._collapsed = False

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 14)
        root.setSpacing(8)

        # header ------------------------------------------------------------------------------
        head = QHBoxLayout()
        head.setSpacing(6)
        dot = QLabel("●")
        dot.setStyleSheet("color: #7C9CFF; font-size: 12px;")
        title = QLabel("Freefall")
        title.setObjectName("title")
        head.addWidget(dot)
        head.addWidget(title)
        head.addStretch(1)
        segbox = QFrame()
        segbox.setObjectName("segbox")
        seg = QHBoxLayout(segbox)
        seg.setContentsMargins(2, 2, 2, 2)
        seg.setSpacing(2)
        self.mode_group = QButtonGroup(self)
        self.mode_buttons: dict[str, QPushButton] = {}
        for key, text, tip in (
            ("do", "Do", "Freefall operates your computer"),
            ("guide", "Guide", "Freefall points, you click"),
        ):
            b = QPushButton(text)
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setToolTip(tip)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            self.mode_group.addButton(b)
            self.mode_buttons[key] = b
            seg.addWidget(b)
            b.clicked.connect(lambda _=False, k=key: self.mode_changed.emit(k))
        self.mode_buttons.get(mode, self.mode_buttons["do"]).setChecked(True)
        head.addWidget(segbox)
        self.reset_btn = self._icon_button("⟲", "New conversation", self.reset_clicked.emit)
        self.collapse_btn = self._icon_button("–", "Collapse", self.toggle_collapsed)
        close_btn = self._icon_button("✕", "Quit Freefall", QApplication.quit)
        for b in (self.reset_btn, self.collapse_btn, close_btn):
            head.addWidget(b)
        root.addLayout(head)

        self.sub = QLabel(subtitle)
        self.sub.setObjectName("sub")
        root.addWidget(self.sub)

        # transcript --------------------------------------------------------------------------
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        self.log = QVBoxLayout(inner)
        self.log.setContentsMargins(0, 4, 4, 4)
        self.log.setSpacing(6)
        self.log.addStretch(1)
        self.scroll.setWidget(inner)
        self.scroll.verticalScrollBar().rangeChanged.connect(
            lambda _a, b: self.scroll.verticalScrollBar().setValue(b)
        )
        root.addWidget(self.scroll, 1)
        self._hint = self._add_label(
            "Ask about what's on your screen, or tell me what to do.<br>"
            f"<b>Do</b>: I operate the computer. <b>Guide</b>: I point, you click.<br>"
            f"Stop anytime: <b>Esc</b>, <b>{html.escape(stop_hint)}</b>, or slam the mouse into a corner.",
            "hint",
            rich=True,
        )

        # confirmation card (hidden) ----------------------------------------------------------------
        self.confirm_box = QFrame()
        self.confirm_box.setObjectName("confirm")
        cb = QVBoxLayout(self.confirm_box)
        cb.setContentsMargins(10, 8, 10, 8)
        self.confirm_label = QLabel()
        self.confirm_label.setWordWrap(True)
        cb.addWidget(self.confirm_label)
        row = QHBoxLayout()
        for text, ans in (("Allow", "yes"), ("Always allow", "always"), ("Deny", "no")):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, a=ans: self._answer(a))
            row.addWidget(b)
        cb.addLayout(row)
        self.confirm_box.hide()
        root.addWidget(self.confirm_box)

        # status + input ----------------------------------------------------------------------------
        self.status = QLabel("Ready")
        self.status.setObjectName("status")
        root.addWidget(self.status)
        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Ask or tell Freefall…")
        self.input.returnPressed.connect(self._submit)
        self.mic = QPushButton("🎙")
        self.mic.setObjectName("mic")
        self.mic.setFixedWidth(40)
        self.mic.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mic.clicked.connect(self.mic_clicked.emit)
        if mic_tooltip:
            self.mic.setEnabled(False)
            self.mic.setToolTip(mic_tooltip)
        else:
            self.mic.setToolTip("Talk (click again to send)")
        self.send = QPushButton("Send")
        self.send.setObjectName("send")
        self.send.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send.clicked.connect(self._send_or_stop)
        bottom.addWidget(self.input, 1)
        bottom.addWidget(self.mic)
        bottom.addWidget(self.send)
        root.addLayout(bottom)
        self._collapsible = [self.sub, self.scroll, self.status]

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._escape)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(400)
        self._status_timer.timeout.connect(self._animate_status)
        self._dots = 0
        self._status_base = ""

    # -- helpers ---------------------------------------------------------------------------------------
    def _icon_button(self, text: str, tip: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName("icon")
        b.setToolTip(tip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(lambda _=False: slot())
        return b

    def _add_label(self, text: str, kind: str, rich: bool = False) -> QLabel:
        lab = QLabel(text if rich else html.escape(text).replace("\n", "<br>"))
        lab.setObjectName(kind)
        lab.setTextFormat(Qt.TextFormat.RichText)
        lab.setWordWrap(True)
        lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        if kind == "user":
            row = QHBoxLayout()
            row.addStretch(1)
            lab.setMaximumWidth(int(self.W * 0.78))
            row.addWidget(lab)
            self.log.addLayout(row)
        else:
            self.log.addWidget(lab)
        # keep the transcript bounded
        while self.log.count() > 300:
            item = self.log.takeAt(1)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    w = item.layout().takeAt(0).widget()
                    if w:
                        w.deleteLater()
        return lab

    def _clear_hint(self):
        if self._hint is not None:
            self._hint.deleteLater()
            self._hint = None

    # -- public API ----------------------------------------------------------------------------------------
    def add_message(self, kind: str, text: str) -> None:
        self._clear_hint()
        if kind == "action":
            text = "› " + text
        self._add_label(text, kind)

    def clear_log(self) -> None:
        while self.log.count() > 1:
            item = self.log.takeAt(1)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    w = item.layout().takeAt(0).widget()
                    if w:
                        w.deleteLater()

    def set_status(self, text: str) -> None:
        self._status_base = text.rstrip(".…")
        self._dots = 0
        self.status.setText(text)

    def set_running(self, running: bool) -> None:
        self._running = running
        self.send.setText("Stop" if running else "Send")
        self.send.setProperty("running", "true" if running else "false")
        self.send.style().unpolish(self.send)
        self.send.style().polish(self.send)
        self.input.setEnabled(not running)
        self.reset_btn.setEnabled(not running)
        for b in self.mode_buttons.values():
            b.setEnabled(not running)
        if running:
            self._status_timer.start()
        else:
            self._status_timer.stop()
            self.confirm_box.hide()
            self.set_status("Ready")
            self.input.setFocus()

    def set_recording(self, recording: bool) -> None:
        self.mic.setProperty("recording", "true" if recording else "false")
        self.mic.style().unpolish(self.mic)
        self.mic.style().polish(self.mic)
        if recording:
            self.set_status("Listening… click 🎙 again to send")

    def set_mode(self, mode: str) -> None:
        if mode in self.mode_buttons:
            self.mode_buttons[mode].setChecked(True)

    def ask_confirm(self, label: str) -> None:
        self.confirm_label.setText(f"Allow this action?<br><b>{html.escape(label)}</b>")
        self.confirm_box.show()
        self.raise_()

    def toggle_collapsed(self) -> None:
        self._collapsed = not self._collapsed
        for w in self._collapsible:
            w.setVisible(not self._collapsed)
        self.collapse_btn.setText("▢" if self._collapsed else "–")
        if self._collapsed:
            self.adjustSize()
        else:
            self.resize(self.W, self.H)

    def closeEvent(self, e) -> None:  # noqa: N802 - closing the panel quits the app
        e.accept()
        QApplication.quit()

    # -- slots ------------------------------------------------------------------------------------------------
    def _answer(self, ans: str) -> None:
        self.confirm_box.hide()
        self.confirm_answered.emit(ans)

    def _submit(self) -> None:
        text = self.input.text().strip()
        if text and not self._running:
            self.input.clear()
            self.submitted.emit(text)

    def _send_or_stop(self) -> None:
        if self._running:
            self.stop_clicked.emit()
        else:
            self._submit()

    def _escape(self) -> None:
        if self._running:
            self.stop_clicked.emit()
        elif self.confirm_box.isVisible():
            self._answer("no")

    def _animate_status(self) -> None:
        if self._status_base:
            self._dots = (self._dots + 1) % 4
            self.status.setText(self._status_base + "." * self._dots)

    # -- frameless window chrome -------------------------------------------------------------------------------
    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 16, 16)
        p.fillPath(path, QColor(21, 23, 30, 240))
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.drawPath(path)
        p.end()

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        if self._drag is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, _e) -> None:  # noqa: N802
        self._drag = None
