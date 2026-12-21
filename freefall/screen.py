"""Screen capture and coordinate mapping.

Three coordinate systems are involved:

* model space  - what the model sees/answers in: screenshot pixels, 0..1000 or 0..1
* fractions    - 0..1 of the captured monitor (used for the on-screen overlay)
* screen space - OS input coordinates used by pyautogui (points on macOS,
                 physical pixels on DPI-aware Windows, pixels on X11)

mss reports monitor geometry in the same units the OS input APIs use, so
mapping via fractions of the monitor rectangle works on all three platforms,
including Retina / HiDPI displays where the captured bitmap is larger.
"""

from __future__ import annotations

import base64
import io
import re
import time
from dataclasses import dataclass
from typing import Callable

from PIL import Image, ImageDraw, ImageFont

# Model families known to answer in normalised 0..1000 coordinates.
_NORM1000_PATTERNS = [
    r"qwen3[-_.]?vl",
    r"qwen3\.5",
    r"glm-?4(\.\d+)?v",
    r"gemini",
    r"gui-owl",
    r"cogagent",
    r"seed[-_]?vl",
    r"holo[-_]?\d",  # H Company Holo3/Holo4: x, y in 0..1000 of the image sent
    r"fara\d",  # Microsoft Fara1.5 (Qwen3.5-based): normalised coordinates
]


def _mss():
    import mss

    factory = getattr(mss, "MSS", None) or mss.mss  # mss >= 10.2 renamed the class
    return factory()


def resolve_coordinate_space(setting: str, model_name: str) -> str:
    setting = (setting or "auto").lower()
    if setting in ("pixels", "norm1000", "norm1"):
        return setting
    name = model_name.lower()
    if any(re.search(p, name) for p in _NORM1000_PATTERNS):
        return "norm1000"
    return "pixels"


def describe_coordinate_space(space: str, width: int, height: int) -> str:
    if space == "norm1000":
        return (
            "Coordinates are normalised integers from 0 to 1000 relative to the screenshot: "
            "x=0 is the left edge, x=1000 the right edge, y=0 the top, y=1000 the bottom."
        )
    if space == "norm1":
        return (
            "Coordinates are fractions from 0.0 to 1.0 relative to the screenshot: "
            "(0,0) is the top-left corner, (1,1) the bottom-right corner."
        )
    return (
        f"Coordinates are pixels in the screenshot, which is {width}x{height}: "
        f"(0,0) is the top-left corner, ({width - 1},{height - 1}) the bottom-right corner."
    )


@dataclass
class Frame:
    image: Image.Image  # what the model sees (resized, maybe with cursor/grid)
    left: int  # monitor rectangle in OS input coordinates
    top: int
    width: int
    height: int
    space: str
    captured_at: float = 0.0

    # -- model <-> fraction <-> screen ------------------------------------------
    def units(self) -> tuple[float, float]:
        if self.space == "norm1000":
            return 1000.0, 1000.0
        if self.space == "norm1":
            return 1.0, 1.0
        return float(self.image.width), float(self.image.height)

    def to_fraction(self, x: float, y: float) -> tuple[float, float]:
        uw, uh = self.units()
        fx = min(max(float(x) / uw, 0.0), 1.0)
        fy = min(max(float(y) / uh, 0.0), 1.0)
        return fx, fy

    def fraction_to_screen(self, fx: float, fy: float) -> tuple[int, int]:
        # stay one pixel away from the edges so pyautogui's corner fail-safe
        # is only ever triggered by the human
        sx = self.left + min(max(round(fx * self.width), 1), self.width - 2)
        sy = self.top + min(max(round(fy * self.height), 1), self.height - 2)
        return sx, sy

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        return self.fraction_to_screen(*self.to_fraction(x, y))

    def screen_to_fraction(self, sx: float, sy: float) -> tuple[float, float]:
        return (sx - self.left) / self.width, (sy - self.top) / self.height

    def screen_to_model(self, sx: float, sy: float) -> tuple[float, float]:
        fx, fy = self.screen_to_fraction(sx, sy)
        uw, uh = self.units()
        return fx * uw, fy * uh

    # -- encoding ----------------------------------------------------------------
    def jpeg_b64(self, quality: int = 75) -> str:
        buf = io.BytesIO()
        self.image.convert("RGB").save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def data_url(self, quality: int = 75) -> str:
        return "data:image/jpeg;base64," + self.jpeg_b64(quality)


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def draw_cursor(img: Image.Image, x: float, y: float) -> None:
    """Draw a high-contrast crosshair where the mouse pointer is."""
    d = ImageDraw.Draw(img)
    r = max(6, img.width // 160)
    for color, w in (("white", 4), ("red", 2)):
        d.ellipse([x - r, y - r, x + r, y + r], outline=color, width=w)
        d.line([x - 2 * r, y, x - r // 2, y], fill=color, width=w)
        d.line([x + r // 2, y, x + 2 * r, y], fill=color, width=w)
        d.line([x, y - 2 * r, x, y - r // 2], fill=color, width=w)
        d.line([x, y + r // 2, x, y + 2 * r], fill=color, width=w)


def draw_grid(img: Image.Image, space: str) -> None:
    """Overlay faint labelled grid lines in the model's coordinate space."""
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    font = _font(max(10, img.width // 100))
    if space == "norm1000":
        steps = [(i / 10, str(i * 100)) for i in range(1, 10)]
        xs = ys = steps
    elif space == "norm1":
        steps = [(i / 10, f"{i / 10:.1f}") for i in range(1, 10)]
        xs = ys = steps
    else:
        xs = [(v / img.width, str(v)) for v in range(100, img.width, 100)]
        ys = [(v / img.height, str(v)) for v in range(100, img.height, 100)]
    for f, label in xs:
        x = round(f * img.width)
        d.line([x, 0, x, img.height], fill=(255, 0, 255, 70), width=1)
        d.text((x + 2, 2), label, fill=(255, 0, 255, 200), font=font)
    for f, label in ys:
        y = round(f * img.height)
        d.line([0, y, img.width, y], fill=(255, 0, 255, 70), width=1)
        d.text((2, y + 2), label, fill=(255, 0, 255, 200), font=font)
    img.paste(Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB"))


class ScreenCapturer:
    """Grabs the chosen monitor and prepares it for the model."""

    def __init__(
        self,
        screen_cfg: dict,
        space: str,
        before_capture: Callable[[], None] | None = None,
        after_capture: Callable[[], None] | None = None,
    ):
        self.cfg = screen_cfg
        self.space = space
        self.before_capture = before_capture
        self.after_capture = after_capture

    def monitor(self) -> dict:
        with _mss() as sct:
            idx = int(self.cfg.get("monitor", 0) or 0)
            mons = sct.monitors
            if 1 <= idx < len(mons):
                return dict(mons[idx])
            primary = getattr(sct, "primary_monitor", None)
            if primary:
                return dict(primary)
            for m in mons[1:]:
                if m["left"] == 0 and m["top"] == 0:
                    return dict(m)
            return dict(mons[1] if len(mons) > 1 else mons[0])

    def grab_raw(self, hide_ui: bool = True) -> tuple[Image.Image, dict]:
        mon = self.monitor()
        hide = hide_ui and self.before_capture is not None
        if hide:
            self.before_capture()
        try:
            with _mss() as sct:
                shot = sct.grab(mon)
        finally:
            if hide and self.after_capture:
                self.after_capture()
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return img, mon

    def capture(self, cursor: tuple[int, int] | None = None) -> Frame:
        img, mon = self.grab_raw()
        max_side = int(self.cfg.get("max_side", 1280) or 0)
        if max_side and max(img.size) > max_side:
            scale = max_side / max(img.size)
            size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
            img = img.resize(size, Image.Resampling.LANCZOS, reducing_gap=2.0)
        frame = Frame(
            image=img,
            left=mon["left"],
            top=mon["top"],
            width=mon["width"],
            height=mon["height"],
            space=self.space,
            captured_at=time.time(),
        )
        if self.cfg.get("grid"):
            draw_grid(img, self.space)
        if cursor and self.cfg.get("draw_cursor", True):
            fx, fy = frame.screen_to_fraction(*cursor)
            if 0 <= fx <= 1 and 0 <= fy <= 1:
                draw_cursor(img, fx * img.width, fy * img.height)
        return frame

    def fingerprint(self) -> bytes:
        """Tiny grayscale thumbnail used to detect that the screen changed.

        Our own windows are left visible (no flicker while polling); they are
        too small in the thumbnail to register as a change.
        """
        img, _ = self.grab_raw(hide_ui=False)
        return img.convert("L").resize((96, 60), Image.Resampling.BILINEAR).tobytes()


def fingerprint_distance(a: bytes, b: bytes) -> float:
    """Mean absolute difference between two fingerprints (0..255)."""
    if len(a) != len(b) or not a:
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)
