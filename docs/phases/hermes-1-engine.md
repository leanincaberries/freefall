# H1 plan: Hermes engine over ACP

The installed Hermes (0.22.4, build 2026.9.24) has no `gateway attach`. It does have `hermes acp`, the
Agent Client Protocol server Hermes ships for editors. ACP is an open standard
(https://agentclientprotocol.com), so it doesn't depend on Hermes internals and survives Hermes
upgrades. H1 uses ACP. The 1.0 TUI gateway can be added later behind the same `HermesEngine`.

## Mapping

| ACP | Freefall |
|---|---|
| `initialize`, `session/new` (lazily, on first request) | "Starting Hermes..." status; `info()` shows the agent's name and version |
| `session/prompt` | `run(text)`: blocks the worker thread like `Agent.run` |
| `session/update` `agent_message_chunk` | collected, emitted once as `assistant` (spoken once) |
| `session/update` `tool_call` / `tool_call_update` (failed) | `action` log line / `action_result` error |
| `session/update` `plan` | `plan` (panel note, terminal checklist) |
| `session/request_permission` | the existing confirm card, one at a time. yes or always → allow_once (Freefall never grants Hermes a standing "always"); no or no UI → reject; after Stop, a timeout or outside the current turn → cancelled |
| Stop, Esc, hotkey, timeout | `session/cancel`; during start-up the prompt is never sent. If Hermes hasn't wound down within 10 s, Freefall kills its whole process group (shells, drivers, subagents) |
| `fs/*`, `terminal/*` client requests | refused with -32601 (not advertised), so Hermes uses its own tools |
| ⟲ new conversation | the next request opens a new ACP session |

Guide mode stays on the local engine until H3.

## Config

`[agent] engine = "local" | "hermes"` (or `--engine`). `[hermes] command = "hermes acp"`, `cwd`, `turn_timeout`.

## Doctor

With `engine = "hermes"`: `hermes` on PATH, `hermes --version`, an ACP handshake (no model call), and
`hermes computer-use status`.

## Tests

`tests/e2e/fake_acp_agent.py` is a scripted ACP agent. `tests/test_hermes_engine.py` covers streamed
replies, session reuse and reset, the permission mapping (yes / always / no / no UI), Stop → cancel,
refused file requests, plan and failure events, a missing binary, guide mode, the CLI end to end, and
that the panel's attributes exist.

## Real-machine test (needs the user's OK, command by command)

1. `hermes acp --check`
2. `freefall doctor --engine hermes`
3. `freefall run --engine hermes "what apps are open?"` (no computer use needed)
4. After `hermes computer-use install` (an install, so it needs its own OK): a small computer-use task in the panel.
