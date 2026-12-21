"""Offline click-accuracy test: where would the model click? Nothing is clicked or typed.

Each case is a folder made beforehand on the machine under test:

    <case>/screen.png     the whole screen, as Freefall's capture produces it (what the model sees)
    <case>/targets.json   {"monitor": {"left", "top", "width", "height"},      # OS input coordinates
                           "elements": [{"label", "role", "frame": [x, y, w, h]}, ...],  # same coordinates
                           "targets": [{"instruction": "Click the 7 button", "element": <index>}]}

Three ways of asking can be scored for every target:

* ``pixels``: the normal Freefall prompt and tools; the model's click is mapped to the screen exactly as the
  local loop maps it (``Frame.to_screen``) and must land inside the target element's frame.
* ``localize``: one short grounding question ("where is <target>?", answered as x, y in 0..1000 of the image),
  the way computer-use models such as Holo and Fara are asked natively; no tools, no Freefall prompt.
* ``numbered``: the screenshot with numbered boxes over the elements, plus the element list; the model answers
  with a number, as with CuaDriver's numbered elements, and must name the target element.

Usage:  python -m freefall.grounding capture CASE_DIR [--config C]   # screenshot only; fills screen.png + monitor
        python -m freefall.grounding preview CASES_DIR   # writes numbered.png per case: check the boxes line up
        python -m freefall.grounding CASES_DIR [--config C] [--model M] [--repeats 3] [--out DIR]
Writes results.jsonl, summary.txt and one picture per case with every pixel click marked.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from .actions import get_xy
from .llm import LLMError, ToolModeChanged
from .screen import Frame, _font, describe_coordinate_space, resolve_coordinate_space
from .tools import build_system_prompt, tools_for_mode

CLICKS = ("click", "double_click", "move_mouse", "point_at")


@dataclass
class Element:
    label: str
    role: str
    frame: tuple[float, float, float, float]  # x, y, w, h in OS input coordinates

    def contains(self, sx: float, sy: float) -> bool:
        x, y, w, h = self.frame
        return x <= sx <= x + w and y <= sy <= y + h

    def center(self) -> tuple[float, float]:
        x, y, w, h = self.frame
        return x + w / 2, y + h / 2


@dataclass
class Case:
    name: str
    image: Image.Image
    monitor: dict
    elements: list[Element]
    targets: list[dict]


@dataclass
class Result:
    case: str
    instruction: str
    mode: str  # pixels | numbered
    attempt: int
    hit: bool
    answer: str  # what the model said, shortened
    screen_point: tuple[int, int] | None = None  # pixels mode
    miss_distance: float | None = None  # pixels mode: from the target's centre, in screen units
    chosen: int | None = None  # numbered mode


def load_case(folder: Path) -> Case:
    meta = json.loads((folder / "targets.json").read_text())
    elements = [Element(str(e.get("label", "")), str(e.get("role", "")), tuple(float(v) for v in e["frame"]))
                for e in meta["elements"]]
    for t in meta["targets"]:
        if not 0 <= int(t["element"]) < len(elements):
            raise ValueError(f"{folder.name}: target {t['instruction']!r} names element {t['element']}, "
                             f"but there are {len(elements)} elements")
    return Case(folder.name, Image.open(folder / "screen.png").convert("RGB"), meta["monitor"], elements,
                meta["targets"])


def load_cases(root: Path) -> list[Case]:
    return [load_case(d) for d in sorted(root.iterdir()) if (d / "targets.json").exists()]


def _frame(case: Case, space: str, image: Image.Image | None = None) -> Frame:
    m = case.monitor
    return Frame(image=image or case.image, left=int(m["left"]), top=int(m["top"]), width=int(m["width"]),
                 height=int(m["height"]), space=space)


def _ask(llm, messages: list[dict], tools: list[dict]):
    for _ in range(2):
        try:
            return llm.complete(messages, tools)
        except ToolModeChanged:
            continue
    raise LLMError("model rejected the request")


def ask_pixels(llm, case: Case, target: dict, space: str, attempt: int) -> Result:
    frame = _frame(case, space)
    tools = tools_for_mode("do")
    system = build_system_prompt("do", case.image.size, describe_coordinate_space(space, *case.image.size),
                                 llm.tool_mode, tools, cursor=False)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": [{"type": "text", "text": target["instruction"]},
                                             {"type": "image_url", "image_url": {"url": frame.data_url(80)}}]}]
    reply = _ask(llm, messages, tools)
    el = case.elements[int(target["element"])]
    clicks = [c for c in reply.tool_calls if c.name in CLICKS]
    base = dict(case=case.name, instruction=target["instruction"], mode="pixels", attempt=attempt)
    if not clicks:
        names = ", ".join(c.name for c in reply.tool_calls) or "no tool call"
        return Result(**base, hit=False, answer=f"({names}) {reply.text[:120]}")
    try:
        sx, sy = frame.to_screen(*get_xy(clicks[0].arguments))
    except ValueError as e:
        return Result(**base, hit=False, answer=f"{e}: {json.dumps(clicks[0].arguments)[:120]}")
    cx, cy = el.center()
    return Result(**base, hit=el.contains(sx, sy), answer=json.dumps(clicks[0].arguments)[:120],
                  screen_point=(sx, sy), miss_distance=round(((sx - cx) ** 2 + (sy - cy) ** 2) ** 0.5, 1))


LOCALIZE_PROMPT = ("Localize an element on the GUI image according to the provided target and output a click "
                   "position as JSON {\"x\": int, \"y\": int}, with x and y from 0 to 1000 relative to the image "
                   "width and height. Your target is: ")


def _target_text(instruction: str) -> str:
    return re.sub(r"(?i)^\s*(click|press|select|open)\s+(on\s+)?", "", instruction).strip() or instruction


def ask_localize(llm, case: Case, target: dict, attempt: int) -> Result:
    frame = _frame(case, "norm1000")
    messages = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": frame.data_url(80)}},
        {"type": "text", "text": LOCALIZE_PROMPT + _target_text(target["instruction"])}]}]
    reply = _ask(llm, messages, [])
    base = dict(case=case.name, instruction=target["instruction"], mode="localize", attempt=attempt)
    text = reply.text or ""
    m = re.search(r'"?x"?\s*[:=]\s*(-?[\d.]+).*?"?y"?\s*[:=]\s*(-?[\d.]+)', text, re.S) or \
        re.search(r"(-?[\d.]+)\s*,\s*(-?[\d.]+)", text)
    if not m:
        return Result(**base, hit=False, answer=f"no x, y in reply: {text[:100]}")
    sx, sy = frame.to_screen(float(m.group(1)), float(m.group(2)))
    el = case.elements[int(target["element"])]
    cx, cy = el.center()
    return Result(**base, hit=el.contains(sx, sy), answer=text[:120], screen_point=(sx, sy),
                  miss_distance=round(((sx - cx) ** 2 + (sy - cy) ** 2) ** 0.5, 1))


def numbered_image(case: Case) -> Image.Image:
    """The screenshot with a numbered box over every element, like a set-of-marks capture."""
    img = case.image.copy()
    d = ImageDraw.Draw(img)
    frame = _frame(case, "pixels")
    font = _font(max(11, img.width // 110))
    for i, el in enumerate(case.elements):
        x, y, w, h = el.frame
        (x0, y0), (x1, y1) = frame.screen_to_model(x, y), frame.screen_to_model(x + w, y + h)
        d.rectangle([x0, y0, x1, y1], outline=(255, 0, 160), width=2)
        tag = str(i)
        tw = d.textlength(tag, font=font)
        d.rectangle([x0, y0, x0 + tw + 4, y0 + font.size + 2], fill=(255, 0, 160))
        d.text((x0 + 2, y0), tag, fill="white", font=font)
    return img


def ask_numbered(llm, case: Case, target: dict, attempt: int) -> Result:
    img = numbered_image(case)
    listing = "\n".join(f"[{i}] {el.role} {el.label!r}" for i, el in enumerate(case.elements))
    prompt = (f"The screenshot shows the user's screen. Every clickable element has a pink box with its number, "
              f"and they are also listed here:\n{listing}\n\nTask: {target['instruction']}\n"
              "Reply with only the number of the element to click.")
    messages = [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": _frame(case, "pixels", img).data_url(80)}}]}]
    reply = _ask(llm, messages, [])
    m = re.search(r"-?\d+", reply.text or "")
    chosen = int(m.group()) if m else None
    return Result(case=case.name, instruction=target["instruction"], mode="numbered", attempt=attempt,
                  hit=chosen == int(target["element"]), answer=(reply.text or "")[:120], chosen=chosen)


def run(llm, cases: list[Case], repeats: int = 3, modes: tuple[str, ...] = ("pixels", "localize", "numbered"),
        log=print) -> list[Result]:
    space = resolve_coordinate_space(llm.cfg.model.get("coordinate_space", "auto") if hasattr(llm, "cfg")
                                     else "auto", llm.model)
    results: list[Result] = []
    for case in cases:
        for target in case.targets:
            for attempt in range(1, repeats + 1):
                for mode in modes:
                    try:
                        if mode == "pixels":
                            r = ask_pixels(llm, case, target, space, attempt)
                        elif mode == "localize":
                            r = ask_localize(llm, case, target, attempt)
                        else:
                            r = ask_numbered(llm, case, target, attempt)
                    except LLMError as e:
                        r = Result(case=case.name, instruction=target["instruction"], mode=mode, attempt=attempt,
                                   hit=False, answer=f"error: {e}"[:120])
                    results.append(r)
                    log(f"{'HIT ' if r.hit else 'miss'} {mode:8} {case.name}: {target['instruction']}  "
                        f"-> {r.answer}")
    return results


def summary(results: list[Result], model: str) -> str:
    lines = [f"Model: {model}", ""]
    for mode in ("pixels", "localize", "numbered"):
        rs = [r for r in results if r.mode == mode]
        if not rs:
            continue
        hits = sum(r.hit for r in rs)
        lines.append(f"{mode:9} {hits}/{len(rs)} hit ({100 * hits / len(rs):.0f}%)")
        for case in dict.fromkeys(r.case for r in rs):
            for instr in dict.fromkeys(r.instruction for r in rs if r.case == case):
                group = [r for r in rs if r.case == case and r.instruction == instr]
                extra = ""
                if mode in ("pixels", "localize"):
                    d = [r.miss_distance for r in group if r.miss_distance is not None and not r.hit]
                    extra = f"  (misses land {min(d):.0f}-{max(d):.0f} from centre)" if d else ""
                lines.append(f"    {case:12} {instr:40} {sum(r.hit for r in group)}/{len(group)}{extra}")
        lines.append("")
    return "\n".join(lines)


def mark_clicks(case: Case, results: list[Result]) -> Image.Image:
    """The screenshot with the target outlined in green and each pixel click as a red dot."""
    img = case.image.copy()
    d = ImageDraw.Draw(img)
    frame = _frame(case, "pixels")
    for t in case.targets:
        x, y, w, h = case.elements[int(t["element"])].frame
        (x0, y0), (x1, y1) = frame.screen_to_model(x, y), frame.screen_to_model(x + w, y + h)
        d.rectangle([x0, y0, x1, y1], outline=(0, 200, 0), width=2)
    for r in results:
        if r.case == case.name and r.screen_point:
            px, py = frame.screen_to_model(*r.screen_point)
            d.ellipse([px - 4, py - 4, px + 4, py + 4], fill=(0, 200, 0) if r.hit else (230, 0, 0))
    return img


def capture_case(folder: Path, screen_cfg: dict) -> Path:
    """Save the screen as the local loop would send it (no pointer, no grid) and start targets.json.
    Takes a screenshot only; nothing is clicked or typed."""
    from .screen import ScreenCapturer

    folder.mkdir(parents=True, exist_ok=True)
    frame = ScreenCapturer({**screen_cfg, "grid": False}, "pixels").capture(cursor=None)
    frame.image.save(folder / "screen.png")
    meta_path = folder / "targets.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {"elements": [], "targets": []}
    meta["monitor"] = {"left": frame.left, "top": frame.top, "width": frame.width, "height": frame.height}
    meta_path.write_text(json.dumps(meta, indent=2))
    return meta_path


def main(argv: list[str] | None = None) -> int:
    from .config import load_config
    from .llm import LLM

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["capture"]:
        c = argparse.ArgumentParser(prog="python -m freefall.grounding capture")
        c.add_argument("case", type=Path)
        c.add_argument("--config", type=Path)
        ca = c.parse_args(argv[1:])
        print(f"Wrote {capture_case(ca.case, load_config(ca.config).screen)}")
        return 0
    if argv[:1] == ["preview"]:
        for case in load_cases(Path(argv[1])):
            numbered_image(case).save(Path(argv[1]) / case.name / "numbered.png")
            print(f"{case.name}: {len(case.elements)} elements; targets: "
                  + ", ".join(f"{t['instruction']} -> [{t['element']}] {case.elements[int(t['element'])].label!r}"
                              for t in case.targets))
        return 0

    p = argparse.ArgumentParser(prog="python -m freefall.grounding", description=__doc__.split("\n")[0])
    p.add_argument("cases", type=Path)
    p.add_argument("--config", type=Path)
    p.add_argument("--model")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--modes", default="pixels,localize,numbered")
    p.add_argument("--out", type=Path)
    a = p.parse_args(argv)

    cfg = load_config(a.config)
    if a.model:
        cfg.model["model"] = a.model
    cases = load_cases(a.cases)
    if not cases:
        print(f"No cases (folders with targets.json) in {a.cases}", file=sys.stderr)
        return 2
    llm = LLM(cfg)
    out = a.out or a.cases / ("results-" + re.sub(r"[^A-Za-z0-9.-]+", "_", llm.model))
    out.mkdir(parents=True, exist_ok=True)
    results = run(llm, cases, a.repeats, tuple(m.strip() for m in a.modes.split(",") if m.strip()))
    with (out / "results.jsonl").open("w") as f:
        for r in results:
            f.write(json.dumps(asdict(r)) + "\n")
    text = summary(results, llm.model)
    (out / "summary.txt").write_text(text)
    for case in cases:
        mark_clicks(case, results).save(out / f"{case.name}-clicks.png")
    print("\n" + text + f"\nWritten to {out}")
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == "__main__":
    _main()
