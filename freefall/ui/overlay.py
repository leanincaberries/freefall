"""Transparent, click-through, always-on-top overlay that draws on the screen."""

from __future__ import annotations

import math
import sys
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

ACCENT = QColor(124, 156, 255)
ACCENT_2 = QColor(186, 120, 255)
RIPPLE_MS = 550


class Overlay(QWidget):
    def __init__(self, screen, stop_hint: str = ""):
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        if sys.platform != "darwin":  # Tool windows hide when the app deactivates on macOS
            flags |= Qt.WindowType.Tool
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setScreen(screen)
        self.setGeometry(screen.geometry())
        self.stop_hint = stop_hint
        self.annotations: list[dict] = []
        self.ripples: list[dict] = []
        self.control = False
        self._t0 = time.time()
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    # -- API (main thread) ---------------------------------------------------------------
    def set_control(self, active: bool) -> None:
        self.control = active
        self._kick()

    def add_annotation(self, data: dict) -> None:
        self.annotations.append({**data, "t": time.time()})
        self.annotations = self.annotations[-12:]
        self._kick()

    def clear_annotations(self) -> None:
        self.annotations.clear()
        self.update()

    def ripple(self, data: dict) -> None:
        self.ripples.append({**data, "t": time.time()})
        self._kick()

    # -- animation -------------------------------------------------------------------------
    def _kick(self) -> None:
        if not self.isVisible():
            self.show()
        if not self._timer.isActive():
            self._timer.start()
        self.update()

    def _tick(self) -> None:
        now = time.time()
        self.ripples = [r for r in self.ripples if (now - r["t"]) * 1000 < RIPPLE_MS]
        if not (self.ripples or self.annotations or self.control):
            self._timer.stop()
        self.update()

    def _pt(self, fx: float, fy: float) -> QPointF:
        return QPointF(fx * self.width(), fy * self.height())

    # -- painting ---------------------------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        now = time.time()
        if self.control:
            self._paint_border(p, now)
        for a in self.annotations:
            if a.get("shape") == "point":
                self._paint_point(p, a, now)
            elif a.get("shape") == "box":
                self._paint_box(p, a)
        for r in self.ripples:
            self._paint_ripple(p, r, now)
        p.end()

    def _paint_border(self, p: QPainter, now: float) -> None:
        w, h = self.width(), self.height()
        phase = (math.sin((now - self._t0) * 2.2) + 1) / 2
        grad = QLinearGradient(0, 0, w, h)
        grad.setColorAt(0, ACCENT)
        grad.setColorAt(1, ACCENT_2)
        pen = QPen(QBrush(grad), 3 + 2 * phase)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(2, 2, w - 4, h - 4), 10, 10)
        # status pill at the top centre
        text = "Freefall is in control" + (f"  ·  {self.stop_hint} to stop" if self.stop_hint else "")
        font = QFont()
        font.setPointSizeF(11)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetricsF(font)
        tw = fm.horizontalAdvance(text) + 28
        rect = QRectF((w - tw) / 2, 10, tw, fm.height() + 12)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(20, 22, 30, 225))
        p.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        p.setPen(QColor(235, 238, 255))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _label(self, p: QPainter, anchor: QPointF, text: str, below: bool = False) -> None:
        if not text:
            return
        font = QFont()
        font.setPointSizeF(12)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetricsF(font)
        tw, th = fm.horizontalAdvance(text) + 22, fm.height() + 12
        x = anchor.x() + 26
        y = anchor.y() + (16 if below else -th / 2)
        if x + tw > self.width() - 8:  # flip to the left side if it would overflow
            x = anchor.x() - 26 - tw
        y = min(max(y, 8), self.height() - th - 8)
        rect = QRectF(x, y, tw, th)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ACCENT)
        p.drawRoundedRect(rect, 8, 8)
        p.setPen(QColor(12, 16, 40))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_point(self, p: QPainter, a: dict, now: float) -> None:
        c = self._pt(a["fx"], a["fy"])
        age = now - a["t"]
        pulse = (age * 1.3) % 1.0
        # expanding halo
        halo = QColor(ACCENT)
        halo.setAlphaF(0.55 * (1 - pulse))
        p.setPen(QPen(halo, 3))
        p.setBrush(Qt.BrushStyle.NoBrush)
        r = 14 + 26 * pulse
        p.drawEllipse(c, r, r)
        # solid ring + dot
        p.setPen(QPen(QColor(255, 255, 255, 230), 4))
        p.drawEllipse(c, 14, 14)
        p.setPen(QPen(ACCENT, 3))
        p.drawEllipse(c, 14, 14)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ACCENT)
        p.drawEllipse(c, 4, 4)
        self._label(p, c, a.get("label", ""))

    def _paint_box(self, p: QPainter, a: dict) -> None:
        tl, br = self._pt(a["fx1"], a["fy1"]), self._pt(a["fx2"], a["fy2"])
        rect = QRectF(tl, br).adjusted(-4, -4, 4, 4)
        fill = QColor(ACCENT)
        fill.setAlphaF(0.12)
        p.setBrush(fill)
        p.setPen(QPen(ACCENT, 3))
        p.drawRoundedRect(rect, 8, 8)
        if a.get("label"):
            self._label(p, QPointF(rect.left() - 26, rect.bottom()), a["label"], below=True)

    def _paint_ripple(self, p: QPainter, r: dict, now: float) -> None:
        c = self._pt(r["fx"], r["fy"])
        t = min(1.0, (now - r["t"]) * 1000 / RIPPLE_MS)
        color = QColor(ACCENT)
        color.setAlphaF(0.9 * (1 - t))
        p.setPen(QPen(color, 3))
        p.setBrush(Qt.BrushStyle.NoBrush)
        rad = 6 + 28 * t
        p.drawEllipse(c, rad, rad)
        dot = QColor(ACCENT)
        dot.setAlphaF(1 - t)
        path = QPainterPath()
        path.addEllipse(c, 5, 5)
        p.fillPath(path, dot)
