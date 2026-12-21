# P2: `plugin-2-supervisor`

Plan written before coding (CLAUDE.md, process step 1). Scope decided 2026-12-20: Freefall's one job is
making Hermes computer use reliable on small models. Guide mode is parked (PR #5).

## Goal and evidence

A supervised run of qwen3-vl-30b (via OpenRouter, the model that passed doctor's click test) finishes
short desktop tasks that plain Hermes on the same model gets wrong or drifts on. If the supervised
numbers don't clearly beat the baseline on the same tasks, we stop.

## Design

```
freefall run --engine hermes --orchestrate "task"
  Coordinator (phase-1)  ── plans with Freefall's model (cfg.model) ──▶ steps
     for each step:
       HermesWorker ── one fresh ACP session, one prompt: "do only this step" ──▶ Hermes (computer_use)
                        Hermes's permission requests → Freefall confirm (y/n), never answered by us
       Verifier     ── Freefall's own screenshot (mss) + cfg.model ──▶ passed / failed + reason
       failed → retry with the reason as feedback → replan (max_replans)
```

- **HermesWorker** (`freefall/orchestrator/workers/hermes.py`): runs a step through
  `HermesEngine.run_step(prompt)`. A fresh Hermes session per step keeps the small model's context
  short. A reply starting `QUESTION:` means Hermes needs the user (step blocked). `cancelled` raises
  `Stopped`; `refusal`, `max_tokens`, `max_turn_requests` are failures the coordinator can retry.
- **HermesEngine**: gains `run_step`, a shared `stop_event` (Stop stops the coordinator and the Hermes
  turn together), and optional `[hermes] model`: set per session with ACP `session/set_model`, so the
  experiment can run Hermes on the small model without editing `~/.hermes/config.yaml`. If Hermes
  refuses the model, the run stops with an error instead of silently using another model.
- **Capture** for the verifier: Freefall's `ScreenCapturer`, no executor. Freefall never sends input in
  this mode: only Hermes acts, and only with the user's approval (one agent controls input).
- `make_engine`: `engine = "hermes"` + `orchestrate = true` builds this Coordinator.

## Risks to check on the Mac

- Hermes's computer use runs in the background through CuaDriver. If it acts on windows that aren't
  in front, a screenshot of the visible screen may not show the result. The verifier would then fail
  good steps; we'd see it in the baseline comparison and switch the verifier to CuaDriver's window
  screenshots.
- `session/set_model` must exist on Hermes 1.0.8 (it did in 0.22.4's adapter).
- Cost: each step adds a planner and a verifier call on OpenRouter; logged per task.

## Tests

Fake ACP agent (extended): step prompts, QUESTION replies, refusals, permission during a step, Stop
mid-step, `session/set_model` accepted / refused. Coordinator + HermesWorker end to end with a fake
LLM for planner and verifier. All existing tests keep passing.

## Benchmark (on the Mac, every command shown first)

Five harmless tasks, each run 3 times plain and 3 times supervised, approvals answered by the user:
1. Open Calculator and compute 12 × 7.
2. Open TextEdit, make a new document, type "Freefall test".
3. Open System Settings and go to the Displays page (look only).
4. Open Safari and go to example.com.
5. In Finder, open the Downloads folder.

Recorded per run: success (checked by the user), steps, approvals asked, time, tokens.
