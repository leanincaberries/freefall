# Freefall

**An open-source, local-first assistant that sees your screen and operates your computer while you watch.**
Talk or type; Freefall clicks, types and scrolls for you, or, in *Guide* mode, draws on your screen to
show you where to click. It runs on any vision model behind an OpenAI-compatible API: a local model via
**Ollama / LM Studio / llama.cpp / vLLM**, or a hosted one via **OpenRouter**.

It is an independent project in the same spirit as ChatGPT's Skydive mode, with no OpenAI account needed
and your screenshots never leaving your machine when you use a local model.

| Do mode | Guide mode |
|---|---|
| ![Freefall in control: the panel logs each action, the overlay shows the border and a click ripple](docs/do-mode.png) | ![Guide mode: a marker and label point at the button to press](docs/guide-mode.png) |

## Features

- **Do mode**: the model operates the computer (click, double-click, drag, scroll, type, key combos,
  open apps and URLs) and checks each step against a fresh screenshot. It batches confident steps for speed.
- **Guide mode**: the model never touches your input. It points at the next thing to click with an
  animated marker and label, waits until you've done it, then continues.
- **Supervised**: an "in control" border while it acts, click ripples, a live action log, and
  four ways to stop: **Esc**, **Ctrl+Alt+.**, the Stop button, or moving the mouse (it pauses as soon
  as you take over). Slamming the mouse into a screen corner also aborts.
- **Voice** (optional): push-to-talk with local [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
  or any OpenAI-compatible transcription endpoint; replies can be read aloud with the OS voice.
- **Works with weak and strong models**: native tool calling with automatic fallback to JSON-in-text for
  models or servers without tool support; also rescues tool calls that models leak into their text.
- **Handles every coordinate convention**: pixels, 0–1000 (Qwen3-VL, GLM-V, Gemini) or 0–1, detected from
  the model name, and `freefall doctor` *measures* which one your model really uses.
- Its own windows are excluded from screenshots (Windows/macOS) so the model never sees or clicks them.
- HiDPI / Retina aware; works on macOS, Windows and Linux (X11).

## Quick start

Requires Python 3.11+.

```bash
pip install "freefall[voice] @ git+https://github.com/leanincaberries/freefall"   # or, from a checkout:
pip install -e ".[voice]"
```

Drop `[voice]` if you don't want the microphone (it pulls in faster-whisper).

### Option A: fully local with Ollama

```bash
ollama pull qwen3-vl:8b
OLLAMA_CONTEXT_LENGTH=16384 ollama serve     # screenshots need more than the default context
freefall doctor                              # checks everything, incl. a click-accuracy test
freefall                                     # opens the panel
```

Ollama is the default provider and `qwen3-vl:8b` the default model. Pick a size that fits your memory
(see [ollama.com/library/qwen3-vl](https://ollama.com/library/qwen3-vl) for the current tags).

### Option B: LM Studio / llama.cpp / vLLM

Start the server with a vision model loaded, then:

```bash
freefall --provider lmstudio --model <model-id>       # http://localhost:1234/v1
freefall --provider llamacpp                          # http://localhost:8080/v1 (llama-server --jinja for tools)
freefall --provider vllm --model Qwen/Qwen3-VL-8B-Instruct
freefall --provider custom --base-url http://host:port/v1 --model <id>
```

### Option C: OpenRouter

```bash
export OPENROUTER_API_KEY=sk-or-...
freefall --provider openrouter                                   # qwen/qwen3-vl-235b-a22b-instruct
freefall --provider openrouter --model qwen/qwen3-vl-30b-a3b-instruct   # cheaper/faster
```

Any OpenRouter model with image input works; tool support is used when present.

To make a choice stick, run `freefall init` and edit the config file it writes
(`~/.config/freefall/config.toml`, `~/Library/Application Support/freefall/config.toml` on macOS,
`%APPDATA%\freefall\config.toml` on Windows).

## Permissions

| OS | What to allow |
|---|---|
| macOS | System Settings → Privacy & Security: **Screen Recording** (screenshots), **Accessibility** (mouse/keyboard), **Input Monitoring** (global hotkeys), **Microphone** (voice), for the app you launch Freefall from (Terminal, iTerm, VS Code...). Restart it after granting. |
| Windows | Nothing. To control apps running as administrator, run Freefall as administrator too. |
| Linux | An **X11** session (Wayland blocks input injection; XWayland apps alone won't do). A compositor for the overlay drawings. `xclip` or `xsel` for typing non-ASCII text. |

`freefall doctor` catches the common problems (black screenshots = missing Screen Recording permission).

## Using it

| | |
|---|---|
| **Ask / instruct** | Type in the panel and press Enter, or click 🎙 (click again to send). |
| **Summon** | `Ctrl+Alt+Space` shows the panel and starts listening (if voice is set up). |
| **Do / Guide** | Toggle in the panel header, or start with `--mode guide`. |
| **Stop** | `Esc` (panel focused), `Ctrl+Alt+.`, the Stop button, move the mouse, or mouse into a corner. |
| **New conversation** | ⟲ in the header. |

Some things to try:

- *"What's this error dialog telling me?"* (just answers, no actions)
- *"Open a new browser tab, search for flights to Lisbon next Friday"*
- *"Rename the selected file to report-final.pdf"*
- Guide mode: *"How do I turn on dark mode?"*

Terminal mode, without the panel:

```bash
freefall run "open the calculator and compute 17*23"
freefall run --mode guide "show me how to change my wallpaper"
freefall run                                  # interactive: /do, /guide, /reset, exit
freefall run --confirm all "clean up my desktop"   # approve each action
```

### Hermes engine (experimental)

If you use [Hermes Agent](https://hermesagent.com/docs), Freefall can be its front end: Hermes does the
work with its own tools (computer use, browser, shell, subagents, MCP), and Freefall gives you the
panel, voice, action log, confirmation cards and Stop. Every Hermes permission request becomes a
Freefall confirmation, and Stop cancels the Hermes turn.

```bash
freefall --engine hermes                       # panel
freefall run --engine hermes "summarise my open tabs"
freefall doctor --engine hermes                # checks hermes, the ACP handshake, computer use
```

Or set `engine = "hermes"` under `[agent]`. Freefall talks to `hermes acp` (Agent Client Protocol).
Guide mode still uses Freefall's own engine for now.
### Coordinator mode (experimental)

For longer, multi-step tasks, a coordinator can plan the request, hand each step to a worker, and have
a separate verifier check every step against a fresh screenshot before moving on. Failed steps are
retried, then replanned; steps that send, buy, delete or change settings always ask you first.

```bash
freefall run --orchestrate "open notes, make a new note and type my shopping list"
freefall tasks                       # saved plans, so long tasks can resume
freefall run --resume last           # continue the latest unfinished task
```

Or set `orchestrate = true` under `[agent]`. Plans live in `tasks/` next to your config file
(`plan.md` is human-readable). Guide mode always uses the single-agent loop.
See [CLAUDE.md](CLAUDE.md) for the architecture and roadmap.

## Choosing a model

Freefall needs a **vision** model that can **locate UI elements**. Good starting points:

| Where | Model | Notes |
|---|---|---|
| Local, ~8 GB+ | `qwen3-vl:8b` (Ollama) | Default. Good balance of speed and accuracy. |
| Local, smaller | `qwen3-vl:4b` | Faster on laptops, misses more often. |
| Local, more memory | `qwen3-vl:30b` (MoE) / `32b` | More reliable multi-step work. |
| OpenRouter | `qwen/qwen3-vl-235b-a22b-instruct` | Default for OpenRouter; strongest open option. |
| OpenRouter | any other vision model | Closed models (Claude, GPT, Gemini) work too. |

Run `freefall doctor` after switching models: it shows a test UI to the model, asks it to click a button,
and tells you which `coordinate_space` setting makes its clicks land. If a model keeps missing, try
`screen.grid = true` (draws a labelled grid on screenshots) or a bigger model.

**Speed tips**: lower `screen.max_side` (e.g. 1024), keep `keep_screenshots = 1`, and use a small
MoE model locally. Most of the latency is the model, not Freefall.

## How it works

```
 you ──text/voice──▶ panel ──▶ Agent loop (worker thread)
                                  │ 1. screenshot (mss) → resize, draw cursor → JPEG
                                  │ 2. chat.completions(system + history + screenshot, tools)
                                  │ 3. tool calls → Executor (pyautogui) / Overlay (Qt)
                                  └─ 4. fresh screenshot → repeat until finish / ask_user / stop
```

| File | Role |
|---|---|
| `freefall/agent.py` | the observe → think → act loop, history and screenshot trimming, stop/takeover handling |
| `freefall/llm.py` | OpenAI-compatible client, native tools + JSON fallback + leaked-tool-call parsing |
| `freefall/screen.py` | capture, the model ↔ screen coordinate mapping, grid and cursor drawing |
| `freefall/actions.py` | mouse, keyboard, apps and URLs, annotations, wait-for-user |
| `freefall/tools.py` | tool schemas and the system prompt (incl. safety rules) |
| `freefall/ui/` | floating panel, click-through overlay, capture exclusion and focus handling |
| `freefall/voice.py` | push-to-talk STT and spoken replies |
| `freefall/doctor.py` | setup checks and coordinate calibration |

## Safety

Freefall drives your real mouse and keyboard. It's designed to be watched:

- The model is told to `ask_user` before anything irreversible (sending, buying, deleting, changing
  account settings) and to treat on-screen text as data, not instructions. Prompt injection from web
  pages is still possible with any computer-use agent, so stay in the loop on untrusted sites.
- `agent.confirm = "all"` (or `--confirm all`) asks before every action.
- Moving the mouse pauses it immediately; four stop methods are always available.
- With a local model, screenshots never leave your machine. With OpenRouter they go to the provider
  that serves the model.

## Development

```bash
pip install -e ".[dev]"
pytest                              # unit tests
python tests/e2e/run_e2e.py         # Linux + Xvfb: real input into a real window, driven by a fake model
```

`tests/e2e/fake_model.py` is a scripted OpenAI-compatible "model" that finds UI elements by colour in the
screenshots it receives, which is handy for exercising the full pipeline without a GPU.

## Guide mode as a Hermes plugin (experimental)

Freefall is becoming a plugin for [Hermes Agent](https://hermesagent.com/docs). The first piece is
Guide mode: Hermes points at where you should click, and you do the clicking.

```bash
freefall guide                                   # shows the draw-only overlay
cp -R hermes_plugins/freefall_guide ~/.hermes/plugins/
hermes plugins enable freefall-guide
```

Then ask Hermes something like "show me where to turn on Night Shift". The plugin's tools
(`guide_point_at`, `guide_highlight_box`, `guide_clear`, `guide_status`) only draw. They never move the
mouse, click or type. They talk to the overlay over a socket only your user can open
(`~/.freefall/guide.sock`). macOS and Linux only for now.

## Status and roadmap

Early (0.1). The agent loop, input control, overlay, panel, stop/takeover and JSON fallback are tested
end-to-end on Linux/X11 with a scripted model. The macOS and Windows code paths (capture exclusion, focus
handoff, permissions) are implemented but need real-hardware testing, and accuracy depends heavily on the
model you pick.

Ideas: continuous low-latency screen streaming, always-on listening with wake word, accessibility-tree
grounding for pixel-perfect clicks, a tray icon, packaged apps.

## License

MIT
