"""`freefall doctor`: check the setup and calibrate the model's coordinates."""

from __future__ import annotations

import sys
import time

from PIL import Image, ImageDraw

from .config import Config
from .llm import LLM, LLMError, ToolModeChanged
from .screen import Frame, _font, describe_coordinate_space, resolve_coordinate_space
from .tools import build_system_prompt, tools_for_mode

OK, WARN, BAD = "\u2713", "!", "\u2717"

# The calibration target: a "Settings" button at a deliberately off-centre spot
CAL_SIZE = (1280, 800)
CAL_TARGET = (880, 560, 1040, 610)  # x1, y1, x2, y2


def make_calibration_image() -> Image.Image:
    w, h = CAL_SIZE
    img = Image.new("RGB", (w, h), (226, 230, 238))
    d = ImageDraw.Draw(img)
    font = _font(20)
    small = _font(16)
    # a fake window
    d.rounded_rectangle([160, 120, 1120, 680], radius=14, fill=(250, 250, 252), outline=(190, 194, 204))
    d.rectangle([160, 120, 1120, 170], fill=(236, 238, 244))
    for i, c in enumerate([(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
        d.ellipse([180 + i * 26, 137, 196 + i * 26, 153], fill=c)
    d.text((560, 134), "Preferences", fill=(60, 60, 70), font=font)
    d.text((220, 220), "Choose what to sync and how often.", fill=(70, 72, 80), font=small)
    for i, label in enumerate(["Photos", "Documents", "Contacts"]):
        y = 280 + i * 60
        d.rounded_rectangle([220, y, 244, y + 24], radius=5, outline=(120, 124, 140), width=2)
        d.text((260, y), label, fill=(40, 40, 50), font=font)
    buttons = [((260, 560, 400, 610), "Cancel", (235, 236, 240)),
               ((440, 560, 600, 610), "Help", (235, 236, 240)),
               (CAL_TARGET, "Settings", (60, 110, 240))]
    for box, label, color in buttons:
        d.rounded_rectangle(box, radius=10, fill=color)
        tw = d.textlength(label, font=font)
        fg = (255, 255, 255) if label == "Settings" else (40, 40, 50)
        d.text(((box[0] + box[2] - tw) / 2, box[1] + 13), label, fill=fg, font=font)
    return img


def _inside(x: float, y: float) -> bool:
    x1, y1, x2, y2 = CAL_TARGET
    return x1 - 4 <= x <= x2 + 4 and y1 - 4 <= y <= y2 + 4


def calibrate(llm: LLM, configured_space: str) -> tuple[str | None, str]:
    """Ask the model to click the Settings button; work out which coordinate
    convention its answer is in. Returns (detected_space or None, detail)."""
    img = make_calibration_image()
    frame = Frame(image=img, left=0, top=0, width=img.width, height=img.height, space=configured_space)
    tools = tools_for_mode("do")
    question = "Click the blue Settings button."
    for _ in range(2):
        system = build_system_prompt("do", img.size, describe_coordinate_space(configured_space, *img.size),
                                     llm.tool_mode, tools)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": frame.data_url(80)}},
            ]},
        ]
        try:
            t0 = time.time()
            reply = llm.complete(messages, tools)
            dt = time.time() - t0
            break
        except ToolModeChanged:
            continue
    else:
        return None, "model rejected the request"

    clicks = [c for c in reply.tool_calls if c.name in ("click", "double_click", "move_mouse", "point_at")]
    if not clicks:
        return None, f"no click returned ({dt:.1f}s). Reply: {reply.text[:200]!r}"
    from .actions import get_xy

    try:
        x, y = get_xy(clicks[0].arguments)
    except ValueError as e:
        return None, str(e)
    candidates = {
        "pixels": (x, y),
        "norm1000": (x / 1000 * img.width, y / 1000 * img.height),
        "norm1": (x * img.width, y * img.height) if x <= 1.5 and y <= 1.5 else (-1, -1),
    }
    hits = [s for s, (px, py) in candidates.items() if _inside(px, py)]
    detail = f"model answered ({x:g}, {y:g}) in {dt:.1f}s via {'native tools' if reply.native else 'JSON text'}"
    if configured_space in hits:
        return configured_space, detail
    return (hits[0] if hits else None), detail


def run_doctor(cfg: Config, skip_model: bool = False) -> int:
    problems = 0

    def line(mark: str, text: str) -> None:
        print(f"  {mark} {text}")

    print("Freefall doctor\n")
    print(f"Config: {cfg.path or '(defaults - run `freefall init` to create a config file)'}")
    if str(cfg.agent.get("engine", "local")).lower() == "hermes":
        problems = check_hermes(cfg)
        print()
        print("All good!" if problems == 0 else f"{problems} thing(s) to look at.")
        return 0 if problems == 0 else 1
    try:
        llm = LLM(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"  {BAD} {e}")
        return 1
    space = resolve_coordinate_space(cfg.model.get("coordinate_space", "auto"), llm.model)
    print(f"Provider: {cfg.model.get('provider')}  ->  {llm.base_url}")
    print(f"Model:    {llm.model}   (coordinates: {space}, tools: {cfg.model.get('tool_mode', 'auto')})\n")

    print("Model server")
    models = llm.list_models()
    if models:
        line(OK, f"reachable ({len(models)} models)")
        if llm.model not in models and not cfg.is_openrouter():
            problems += 1
            line(WARN, f"{llm.model!r} is not in the server's model list")
            if cfg.model.get("provider") == "ollama":
                line(" ", f"run: ollama pull {llm.model}")
    else:
        line(WARN, "could not list models (server down, or it doesn't support /models)")

    print("\nScreen")
    try:
        from .screen import ScreenCapturer

        cap = ScreenCapturer(cfg.screen, space)
        mon = cap.monitor()
        t0 = time.time()
        frame = cap.capture()
        line(OK, f"captured monitor {mon['width']}x{mon['height']} at ({mon['left']},{mon['top']}) "
                 f"-> model sees {frame.image.width}x{frame.image.height} in {(time.time() - t0) * 1000:.0f} ms")
        dark = sum(frame.image.convert("L").resize((32, 20)).tobytes()) == 0
        if dark:
            problems += 1
            line(WARN, "screenshot is completely black")
            if sys.platform == "darwin":
                line(" ", "grant Screen Recording permission to your terminal/Python "
                          "(System Settings > Privacy & Security > Screen Recording)")
    except Exception as e:  # noqa: BLE001
        problems += 1
        line(BAD, f"screen capture failed: {e}")

    print("\nInput control")
    try:
        from .actions import import_pyautogui

        pyautogui = import_pyautogui()
        pos = pyautogui.position()
        line(OK, f"mouse at {tuple(pos)}; pyautogui screen size {tuple(pyautogui.size())}")
        if sys.platform == "darwin":
            line(" ", "macOS: also grant Accessibility permission, or clicks will be ignored silently")
        if sys.platform.startswith("linux"):
            import os

            if os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
                problems += 1
                line(WARN, "Wayland without XWayland: input control needs an X11 session")
    except Exception as e:  # noqa: BLE001
        problems += 1
        line(BAD, f"input control unavailable: {e}")

    print("\nVoice")
    from .voice import Transcriber

    reason = Transcriber(cfg.voice).check()
    line(OK if reason is None else WARN, "ready" if reason is None else reason)

    if not skip_model:
        print("\nVision + grounding test (asks the model to click a button in a test image)")
        try:
            detected, detail = calibrate(llm, space)
            line(" ", detail)
            if detected == space:
                line(OK, f"clicked the right spot using '{space}' coordinates")
            elif detected:
                problems += 1
                line(WARN, f"the model answered in '{detected}' coordinates, but Freefall is using '{space}'.")
                line(" ", f'set  coordinate_space = "{detected}"  under [model] in your config')
            else:
                problems += 1
                line(WARN, "the model missed the button. Try a stronger vision model, a larger one, "
                           "or set screen.grid = true")
        except LLMError as e:
            problems += 1
            line(BAD, str(e))

    print()
    print("All good!" if problems == 0 else f"{problems} thing(s) to look at.")
    return 0 if problems == 0 else 1


def check_hermes(cfg: Config) -> int:
    """Checks for the Hermes engine. Starts `hermes acp` once to shake hands; calls no model."""
    import shlex
    import subprocess

    from .engines.acp import PROTOCOL_VERSION, ACPClient, ACPError, RPCError
    from .engines.hermes import find_hermes

    problems = 0

    def line(mark: str, text: str) -> None:
        print(f"  {mark} {text}")

    print("\nHermes Agent (engine = hermes)")
    h = cfg.data.get("hermes", {})
    path = find_hermes() if (h.get("command") or "hermes acp").startswith("hermes") else "(custom command)"
    if not path:
        line(BAD, "`hermes` is not on PATH. Install Hermes Agent: https://hermesagent.com/docs")
        return 1
    line(OK, f"found {path}")
    exe = shlex.split(h.get("command") or "hermes acp")[0]
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30).stdout
        line(" ", (out.strip().splitlines() or ["(no version)"])[0])
    except (OSError, subprocess.TimeoutExpired) as e:
        line(WARN, f"hermes --version failed: {e}")

    def refuse(method: str, params: dict):
        raise RPCError(-32601, f"{method} not supported")

    client = ACPClient(h.get("command") or "hermes acp", lambda m, p: None, refuse)
    try:
        t0 = time.time()
        client.start()
        init = client.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "freefall-doctor", "version": "0"}}, timeout=60) or {}
        agent = init.get("agentInfo") or {}
        line(OK, f"ACP handshake in {time.time() - t0:.1f}s: {agent.get('name', 'agent')} "
                 f"{agent.get('version', '')}, protocol {init.get('protocolVersion')}")
        caps = init.get("agentCapabilities") or {}
        if caps:
            line(" ", "capabilities: " + ", ".join(sorted(k for k, v in caps.items() if v)))
    except ACPError as e:
        problems += 1
        line(BAD, f"`{h.get('command') or 'hermes acp'}` did not answer the ACP handshake: {e}")
    finally:
        client.close()

    try:
        r = subprocess.run([exe, "computer-use", "status"], capture_output=True, text=True, timeout=60)
        status = (r.stdout + r.stderr).strip()
        if r.returncode == 0 and "not installed" not in status.lower():
            line(OK, "computer use: " + status.splitlines()[0] if status else "computer use: ok")
        else:
            problems += 1
            line(WARN, "computer use not ready: " + " / ".join(status.splitlines()[:2]))
            line(" ", "Hermes can't click or type until you run: hermes computer-use install")
    except (OSError, subprocess.TimeoutExpired) as e:
        line(WARN, f"hermes computer-use status failed: {e}")
    return problems
