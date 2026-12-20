"""Screen worker: the existing vision loop (screenshot → model → click), given one step."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..plan import Step, StepResult
from .base import WorkerContext

if TYPE_CHECKING:
    from ...agent import Agent


def step_prompt(step: Step, ctx: WorkerContext) -> str:
    parts = [
        f"Do this one step of a larger task: {step.goal}",
        f"It is done when: {step.success or step.goal}",
        f"(The user's overall request, for context only: {ctx.request})",
    ]
    if ctx.memory and ctx.memory != "(nothing yet)":
        parts.append("Known so far:\n" + ctx.memory)
    if ctx.feedback:
        parts.append(f"A previous attempt did not succeed: {ctx.feedback}. Try a different way.")
    parts.append("Do only this step, then call finish with one sentence on what you did. "
                 "If you need information or permission from the user, call ask_user.")
    return "\n".join(parts)


class ScreenWorker:
    name = "screen"

    def __init__(self, agent: Agent):
        self.agent = agent

    def run(self, step: Step, ctx: WorkerContext) -> StepResult:
        outcome, text = self.agent.run_step(step_prompt(step, ctx), max_steps=ctx.budget)
        if outcome == "ask_user":
            return StepResult("blocked", summary=text, question=text)
        if outcome in ("finish", "answer"):
            return StepResult("finished", summary=text)
        return StepResult("failed", summary=text or f"ended with {outcome or 'no result'}")
