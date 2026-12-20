"""The interface every worker implements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..plan import Step, StepResult


@dataclass
class WorkerContext:
    request: str  # the user's whole request, for context only
    memory: str  # facts learned so far
    feedback: str = ""  # why the previous attempt at this step failed verification
    budget: int = 15  # max model turns for this step


class Worker(Protocol):
    name: str

    def run(self, step: Step, ctx: WorkerContext) -> StepResult:
        """Do exactly this step. May raise Stopped / UserTookOver / LLMError."""
        ...
