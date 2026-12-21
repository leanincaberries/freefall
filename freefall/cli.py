"""Command line entry point."""

from __future__ import annotations

import argparse
import sys
import threading

from . import __version__
from .config import PROVIDERS, apply_overrides, default_config_path, load_config

CONFIG_TEMPLATE = """\
# Freefall configuration. Every key is optional; defaults are shown.

[model]
# ollama | lmstudio | llamacpp | vllm | openrouter | custom
provider = "ollama"
# model = "qwen3-vl:8b"              # default depends on the provider
# base_url = ""                      # override the provider's URL (required for "custom")
# api_key = ""                       # or set OPENROUTER_API_KEY / FREEFALL_API_KEY
# How the model writes coordinates: auto | pixels | norm1000 | norm1
# (run `freefall doctor` to detect the right one for your model)
coordinate_space = "auto"
# auto | native | prompt   ("prompt" = JSON in the reply, for models without tool calling)
tool_mode = "auto"
temperature = 0.0
max_tokens = 1024
timeout = 120
# Sent verbatim with every request, e.g. OpenRouter provider routing:
# extra_body = { provider = { sort = "throughput" } }

[screen]
monitor = 0              # 0 = primary, or an index from `python -m mss`
max_side = 1280          # screenshot size sent to the model (smaller = faster)
jpeg_quality = 75
keep_screenshots = 2     # recent screenshots kept in context
grid = false             # draw a coordinate grid on screenshots (helps weaker models)
draw_cursor = true
hide_ui_during_capture = "auto"   # auto | always | never

[agent]
mode = "do"              # do = operate the computer, guide = point and explain
max_steps = 40
action_delay = 0.05
settle_delay = 0.35      # pause after acting before looking again
confirm = "off"          # off | all  (ask before every action)
pause_on_user_mouse = true
type_via_clipboard = "auto"   # auto | always | never
engine = "local"         # local = Freefall's own vision loop | hermes = Hermes Agent does the work
# Coordinator mode (experimental): plan the request, run each step with a worker, verify each step
orchestrate = false
verify = true            # check every step against a fresh screenshot
step_budget = 15         # model turns per step
step_retries = 1         # retries of a failed step before replanning
max_replans = 3
max_plan_steps = 25

[hermes]
command = "hermes acp"   # how Freefall starts Hermes (Agent Client Protocol over stdio)
cwd = "~"                # working directory for Hermes sessions
turn_timeout = 900       # seconds before a request is cancelled
# model = ""             # model Hermes uses for Freefall's sessions; empty = Hermes's own default

[delegate]               # `freefall delegate-mcp`: Claude hands Hermes whole tasks (MCP server)
shell_model = ""         # model for shell/file tasks; empty = Hermes's default
screen_model = ""        # model for app tasks; use one the grounding test passed
check_model = ""         # vision model that checks the screen afterwards; empty = [model] model
max_minutes = 10         # time limit per delegated task

[voice]
stt = "local"            # local (faster-whisper) | api | off
whisper_model = "base.en"
# stt_base_url = "http://localhost:8000/v1"   # for stt = "api"
# stt_model = "whisper-1"
speak = false            # read replies aloud with the OS voice

[hotkeys]
enabled = true
summon = "<ctrl>+<alt>+<space>"   # show the panel and start listening
stop = "<ctrl>+<alt>+."
"""


def _add_model_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--provider", choices=list(PROVIDERS))
    p.add_argument("--model", help="model name, e.g. qwen3-vl:8b")
    p.add_argument("--base-url", dest="base_url")
    p.add_argument("--api-key", dest="api_key")
    p.add_argument("--coords", dest="coordinate_space", choices=["auto", "pixels", "norm1000", "norm1"])
    p.add_argument("--tool-mode", dest="tool_mode", choices=["auto", "native", "prompt"])
    p.add_argument("--mode", choices=["do", "guide"])
    p.add_argument("--engine", choices=["local", "hermes"],
                   help="local = Freefall's own vision loop; hermes = Hermes Agent does the work")
    p.add_argument("--orchestrate", action="store_true", default=None,
                   help="experimental: coordinator plans, workers act, a verifier checks each step")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="freefall",
        description="See your screen, talk, and let a local or OpenRouter model drive your computer.",
    )
    parser.add_argument("--version", action="version", version=f"freefall {__version__}")
    sub = parser.add_subparsers(dest="cmd")

    p_gui = sub.add_parser("gui", help="open the floating panel (default)")
    _add_model_flags(p_gui)

    p_run = sub.add_parser("run", help="run a task from the terminal (no panel)")
    _add_model_flags(p_run)
    p_run.add_argument("task", nargs="*", help="what to do; omit for an interactive prompt")
    p_run.add_argument("--max-steps", dest="max_steps", type=int)
    p_run.add_argument("--confirm", choices=["off", "all"], help="ask before every action")
    p_run.add_argument("--resume", metavar="TASK_ID", help="continue a saved task ('last' for the latest)")

    p_tasks = sub.add_parser("tasks", help="list saved coordinator tasks")
    p_tasks.add_argument("--all", action="store_true", help="include finished tasks")

    p_doc = sub.add_parser("doctor", help="check the setup and calibrate coordinates")
    _add_model_flags(p_doc)
    p_doc.add_argument("--no-model", action="store_true", help="skip the model test")

    p_guide = sub.add_parser("guide", help="show the Guide overlay that Hermes's freefall-guide plugin draws on")
    p_guide.add_argument("--socket", help="socket path (default ~/.freefall/guide.sock)")

    p_del = sub.add_parser("delegate-mcp", help="MCP server (stdio) that lets Claude hand Hermes whole tasks")
    p_del.add_argument("--config", help="config file")

    p_init = sub.add_parser("init", help="write a starter config file")
    p_init.add_argument("--config", help="where to write it")
    p_init.add_argument("--force", action="store_true")

    raw = list(argv if argv is not None else sys.argv[1:])
    if not raw or raw[0] not in ("gui", "run", "doctor", "guide", "init", "tasks", "delegate-mcp", "-h", "--help",
                                   "--version"):
        raw = ["gui", *raw]  # `freefall --model x` opens the panel
    args = parser.parse_args(raw)

    if args.cmd == "init":
        from pathlib import Path

        path = Path(args.config) if args.config else default_config_path()
        if path.exists() and not args.force:
            print(f"{path} already exists (use --force to overwrite)")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        print(f"Wrote {path}")
        return 0

    if args.cmd == "guide":
        from .guide.app import run_guide_overlay

        return run_guide_overlay(args.socket)
    if args.cmd == "tasks":
        return list_tasks(args.all)

    cfg = load_config(args.config)
    apply_overrides(cfg, **{k: getattr(args, k, None) for k in (
        "provider", "model", "base_url", "api_key", "coordinate_space", "tool_mode", "mode",
        "max_steps", "confirm", "engine", "orchestrate")})

    if args.cmd == "delegate-mcp":
        from .delegate.mcp_server import run_delegate_server

        return run_delegate_server(cfg)
    if args.cmd == "doctor":
        from .doctor import run_doctor

        return run_doctor(cfg, skip_model=args.no_model)
    if args.cmd == "run":
        return run_terminal(cfg, " ".join(args.task).strip(), resume=args.resume)

    from .ui.app import run_gui

    return run_gui(cfg)


# -- terminal mode -------------------------------------------------------------------------------
def list_tasks(include_finished: bool = False) -> int:
    from .orchestrator.plan import FINISHED, TaskStore

    store = TaskStore()
    plans = [p for p in store.list() if include_finished or p.status != FINISHED]
    if not plans:
        print(f"No saved tasks in {store.root}")
        return 0
    for p in plans:
        done = len(p.done_steps())
        print(f"{p.task_id}  {p.status:<9} {done}/{len(p.steps)} steps  {p.request[:70]}")
    print("\nResume one with: freefall run --resume <id>")
    return 0


def run_terminal(cfg, task: str, resume: str | None = None) -> int:
    from .engines import make_engine
    from .llm import ToolCall

    dim, bold, red, reset = ("\033[2m", "\033[1m", "\033[31m", "\033[0m") if sys.stdout.isatty() else ("",) * 4

    def emit(kind: str, data: dict) -> None:
        if kind == "assistant":
            print(f"{bold}freefall:{reset} {data['text']}")
            if cfg.voice.get("speak"):
                from .voice import speak

                speak(data["text"])
        elif kind == "action":
            print(f"{dim}  > {data['label']}{reset}")
        elif kind == "action_result":
            print(f"{red}  ! {data['result']}{reset}")
        elif kind == "annotate":
            print(f"{dim}  [points at] {data.get('label', '')}{reset}")
        elif kind == "error":
            print(f"{red}error: {data['text']}{reset}")
        elif kind == "done" and data.get("reason") in ("stopped", "paused"):
            print(f"{dim}{data['text']}{reset}")
        elif kind == "plan":
            for s in data.get("steps", []):
                print(f"{dim}  [{'x' if s.get('status') == 'done' else ' '}] {s.get('goal', '')}{reset}")
            print(f"{dim}plan ({data['task_id']}):{reset}")
            for s in data["steps"]:
                mark = "x" if s["status"] == "done" else " "
                flag = "  (asks first)" if s.get("irreversible") else ""
                print(f"{dim}  [{mark}] {s['id']}. {s['goal']}{flag}{reset}")
        elif kind == "step":
            again = f" (attempt {data['attempt']})" if data.get("attempt", 1) > 1 else ""
            print(f"{bold}step {data['id']}:{reset} {data['goal']}{again}")
        elif kind == "verdict":
            mark = "ok" if data["passed"] else "not done"
            print(f"{dim}  check: {mark}: {data['reason']}{reset}")

    def confirm(call: ToolCall, label: str) -> str:
        ans = input(f"  allow {label}? [y]es / [n]o / [a]lways: ").strip().lower()
        return {"y": "yes", "yes": "yes", "a": "always", "always": "always"}.get(ans, "no")

    if resume:
        cfg.agent["orchestrate"] = True
    agent = make_engine(cfg, emit=emit, confirm=confirm)
    info = agent.info()
    hermes = getattr(agent, "hermes", None) or agent  # the coordinator keeps its Hermes engine in .hermes
    if info.get("engine") == "hermes":
        cmd = hermes.command if isinstance(hermes.command, str) else " ".join(hermes.command)
        lead = f"Supervised: {info['model']} | " if info.get("orchestrate") else ""
        print(f"{dim}{lead}Hermes Agent via `{cmd}` | mode={info['mode']} | Ctrl+C stops{reset}")
    else:
        print(f"{dim}{info['model']} @ {info['base_url']} | coords={info['coordinate_space']} | mode={info['mode']}"
              f"{' | coordinator' if info.get('orchestrate') else ''} | Ctrl+C stops{reset}")
    if resume:
        from .orchestrator.plan import TaskStore

        if resume == "last":
            latest = TaskStore().latest_unfinished()
            if latest is None:
                print("No unfinished task to resume.")
                return 1
            resume = latest.task_id
        try:
            plan = agent.load(resume)
        except (FileNotFoundError, ValueError) as e:
            print(f"Can't resume: {e}")
            return 1
        print(f"{dim}resuming {plan.task_id}: {plan.request}{reset}")
        task = task or "Continue the task."

    def one(text: str) -> None:
        t = threading.Thread(target=agent.run, args=(text,), daemon=True)
        t.start()
        try:
            while t.is_alive():
                t.join(0.2)
        except KeyboardInterrupt:
            print("\nstopping...")
            agent.stop()
            t.join()  # bounded: the engines wind down or kill what they started

    try:
        if task:
            one(task)
            return 0
        _interactive(agent, one, bold, dim, reset)
        return 0
    finally:
        if hasattr(agent, "close"):
            agent.close()  # ends Hermes and anything it started


def _interactive(agent, one, bold: str, dim: str, reset: str) -> None:
    while True:
        try:
            text = input(f"{bold}you:{reset} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if text in ("exit", "quit"):
            return
        if text == "/reset":
            agent.reset()
            continue
        if text in ("/do", "/guide"):
            agent.set_mode(text[1:])
            print(f"{dim}mode = {agent.mode}{reset}")
            continue
        if text:
            one(text)
