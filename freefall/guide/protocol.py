"""Guide protocol: validates requests from the Hermes plugin and turns them into overlay annotations.

The helper trusts nothing in a request. Every request is checked here before anything is drawn,
and there is deliberately no operation that moves the mouse, clicks or types.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass, field

PROTOCOL_VERSION = 1
MAX_LABEL = 120
MAX_MARKS = 12
OPS = ("point", "box", "clear", "status")


class GuideError(ValueError):
    """A request that cannot be drawn; the message goes back to the model."""


@dataclass
class Mark:
    shape: str  # "point" or "box"
    coords: dict[str, float]
    label: str = ""

    def annotation(self) -> dict:
        """The dict freefall.ui.overlay.Overlay.add_annotation draws."""
        if self.shape == "point":
            return {"shape": "point", "fx": self.coords["x"], "fy": self.coords["y"], "label": self.label}
        c = self.coords
        return {"shape": "box", "fx1": c["x1"], "fy1": c["y1"], "fx2": c["x2"], "fy2": c["y2"], "label": self.label}


@dataclass
class Request:
    op: str
    mark: Mark | None = None


@dataclass
class GuideState:
    marks: list[Mark] = field(default_factory=list)

    def apply(self, req: Request) -> dict:
        if req.op == "clear":
            self.marks.clear()
        elif req.mark is not None:
            self.marks = (self.marks + [req.mark])[-MAX_MARKS:]
        return {"ok": True, "marks": [{"shape": m.shape, **m.coords, "label": m.label} for m in self.marks]}


def _fraction(msg: dict, key: str) -> float:
    value = msg.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise GuideError(f"{key} must be a number between 0 and 1")
    if not 0 <= value <= 1:
        raise GuideError(f"{key} must be between 0 and 1 (a fraction of the screen), got {value}")
    return float(value)


def clean_label(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise GuideError("label must be text")
    text = "".join(ch if unicodedata.category(ch)[0] != "C" else " " for ch in value)
    text = " ".join(text.split())
    return text[: MAX_LABEL - 1] + "…" if len(text) > MAX_LABEL else text


def parse(msg: object) -> Request:
    if not isinstance(msg, dict):
        raise GuideError("request must be a JSON object")
    if msg.get("v") != PROTOCOL_VERSION:
        raise GuideError(f"unsupported protocol version {msg.get('v')!r}; expected {PROTOCOL_VERSION}")
    op = msg.get("op")
    if op not in OPS:
        raise GuideError(f"unknown op {op!r}; expected one of {', '.join(OPS)}")
    if op == "point":
        coords = {k: _fraction(msg, k) for k in ("x", "y")}
        return Request(op, Mark("point", coords, clean_label(msg.get("label"))))
    if op == "box":
        coords = {k: _fraction(msg, k) for k in ("x1", "y1", "x2", "y2")}
        if coords["x2"] <= coords["x1"] or coords["y2"] <= coords["y1"]:
            raise GuideError("x2,y2 must be below and to the right of x1,y1")
        return Request(op, Mark("box", coords, clean_label(msg.get("label"))))
    return Request(op)
