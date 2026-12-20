"""End-to-end test on a virtual X display (Linux, needs Xvfb).

Starts Xvfb, the target window and the fake model, then runs
`freefall run ...` and checks that the real mouse/keyboard input reached the
target window. Scenarios: native tool calls with norm1000 coordinates, and
a no-tools model (JSON fallback) with pixel coordinates.

    python tests/e2e/run_e2e.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).parent
DISPLAY = ":97"


def wait_port(port: int, timeout: float = 10) -> None:
    import socket

    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise RuntimeError(f"port {port} never opened")


def scenario(name: str, space: str, no_tools: bool, port: int, env: dict, tmp: Path,
             orchestrate: bool = False) -> bool:
    target_log = tmp / f"{name}-target.jsonl"
    req_log = tmp / f"{name}-requests.jsonl"
    procs = []
    try:
        procs.append(subprocess.Popen([sys.executable, str(HERE / "target_app.py"), str(target_log)], env=env))
        model_cmd = [sys.executable, str(HERE / "fake_model.py"), "--port", str(port),
                     "--space", space, "--log", str(req_log)]
        if no_tools:
            model_cmd.append("--no-tools")
        procs.append(subprocess.Popen(model_cmd, env=env, stdout=subprocess.DEVNULL))
        wait_port(port)
        time.sleep(1.5)  # let the target window map
        run = subprocess.run(
            [sys.executable, "-m", "freefall", "run", "--provider", "custom",
             "--base-url", f"http://127.0.0.1:{port}/v1", "--model", "fake-vl",
             "--coords", space, *(["--orchestrate"] if orchestrate else []),
             "type hello freefall and press the red button"],
            env=env, capture_output=True, text=True, timeout=90,
        )
        print(run.stdout)
        if run.returncode != 0:
            print(run.stderr)
        events = [json.loads(line) for line in target_log.read_text().splitlines()] if target_log.exists() else []
        reqs = [json.loads(line) for line in req_log.read_text().splitlines()] if req_log.exists() else []
        ok = events == [{"event": "pressed", "text": "hello freefall"}]
        print(f"[{name}] target events: {events}")
        print(f"[{name}] requests: {len(reqs)}, tools param per request: {[r['has_tools'] for r in reqs]}, "
              f"images per request: {[r['images'] for r in reqs]}")
        if orchestrate:
            state = Path(env["FREEFALL_STATE_DIR"]) / "tasks"
            plans = [json.loads(p.read_text()) for p in state.glob("*/plan.json")]
            ok = ok and len(plans) == 1 and plans[0]["status"] == "finished"
            ok = ok and [s["status"] for s in plans[0]["steps"]] == ["done", "done"]
            ok = ok and sum("You are the verifier" in r["system"] for r in reqs) == 2
            print(f"[{name}] plan: {plans[0]['status'] if plans else None}, "
                  f"steps: {[s['status'] for s in plans[0]['steps']] if plans else []}")
        if no_tools:
            ok = ok and reqs[0]["has_tools"] and not any(r["has_tools"] for r in reqs[1:])
            ok = ok and "```json" in reqs[-1]["system"]
        print(f"[{name}] {'PASS' if ok else 'FAIL'}\n")
        return ok
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(5)


def main() -> int:
    xvfb = subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", "1600x1000x24", "-nolisten", "tcp"],
                            stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    env = dict(os.environ, DISPLAY=DISPLAY, QT_QPA_PLATFORM="xcb", XDG_CONFIG_HOME=tempfile.mkdtemp(),
               FREEFALL_STATE_DIR=tempfile.mkdtemp())
    env.pop("WAYLAND_DISPLAY", None)
    try:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            results = [
                scenario("native-norm1000", "norm1000", False, 8765, env, tmp),
                scenario("jsonfallback-pixels", "pixels", True, 8766, env, tmp),
                scenario("coordinator-native", "norm1000", False, 8767, env, tmp, orchestrate=True),
                scenario("coordinator-jsonfallback", "pixels", True, 8768,
                         {**env, "FREEFALL_STATE_DIR": tempfile.mkdtemp()}, tmp, orchestrate=True),
            ]
    finally:
        xvfb.terminate()
    print("ALL PASS" if all(results) else "SOME FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
