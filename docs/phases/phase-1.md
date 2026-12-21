# Phase 1 plan: coordinator and verifier around the existing loop

Branch `phase-1-coordinator`. Opt-in (`agent.orchestrate = true` or `freefall run --orchestrate`);
the default single-agent path does not change.

## Flow

```
Coordinator.run(request)
  1. plan:    LLM (screenshot + request) → make_plan(steps) | answer(text)
  2. for each pending step:
       irreversible? → confirm(...) via the existing callback; declined → ask the user, stop
       worker = workers[step.worker]          (phase 1: only "screen")
       result = worker.run(step, context)     (StepResult: finished | blocked | failed)
       verdict = verifier.check(step, result) (fresh screenshot + success criterion only)
       passed  → step done, memory updated, plan saved
       failed  → retry once with the verifier's reason; still failing → replan
  3. replan:  LLM (plan state + results + screenshot) → revise_plan(steps) | ask_user | finish
  4. all steps done → finish with a summary
```

The plan, memory and a JSONL log are saved after every change in `<state>/tasks/<id>/`, so
`freefall run --resume <id>` continues from the first step that is not done.

## Files

| File | Contents |
|---|---|
| `orchestrator/plan.py` | `Step`, `Plan`, `StepResult`, `Verdict`; `TaskStore` (create/load/save/list, `plan.md` rendering) |
| `orchestrator/memory.py` | `Memory`: append-only facts → `memory.md`, rendered into prompts |
| `orchestrator/verifier.py` | `Verifier`: LLM call with only `verdict(passed, reason)` tool; JSON/text fallback; fails closed |
| `orchestrator/coordinator.py` | `Coordinator`: same public API as `Agent` (run/stop/reset/set_mode/info/running/stop_event/mode); tools `make_plan`, `revise_plan`, `answer`, `ask_user`, `finish` only |
| `orchestrator/workers/base.py` | `Worker` protocol |
| `orchestrator/workers/screen.py` | wraps `Agent.run_step()` |
| `agent.py` | small addition: `run_step(goal)` with fresh history that returns an outcome and lets Stop/takeover propagate (no `control`/`done` events) |
| `cli.py`, `config.py`, `ui/app.py` | `agent.orchestrate`, `agent.verify`, `--orchestrate`, `--resume`, `freefall tasks`; UI builds a Coordinator when orchestrate is on |

## Safety

- The coordinator's tool list contains no action tools, and any action tool it emits is rejected.
- Irreversible steps are confirmed through the existing `confirm` callback even when `confirm = "off"`.
- One `stop_event` is shared: the screen worker's `Agent` uses the coordinator's event.
- Plan/memory/log files never hold screenshots; typed text is not logged.
- Guide mode stays single-agent.

## Tests

- `tests/test_orchestrator.py`: plan round-trip and Markdown, resume skips done steps, retry then
  replan, verifier fail-closed parsing, irreversible step declined, coordinator rejects action tools,
  Stop propagates, answer-only requests. Scripted fake LLM, fake workers; no display needed.
- `tests/e2e/run_e2e.py`: new scenario `coordinator-native` (fake model acts as planner, worker and
  verifier, recognised by system prompt). Both old scenarios must still pass.
