"""Plans, steps and results, and their files on disk (so long tasks can resume)."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# step.status values
PENDING, RUNNING, DONE, FAILED, SKIPPED = "pending", "running", "done", "failed", "skipped"
# plan.status values
ACTIVE, FINISHED, WAITING, STOPPED, ABANDONED = "active", "finished", "waiting", "stopped", "abandoned"


@dataclass
class StepResult:
    """What a worker reports. Its claims are unverified until the verifier agrees."""

    status: str  # finished | blocked | failed
    summary: str = ""
    question: str = ""  # set when status == "blocked" and the worker needs the user
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class Verdict:
    passed: bool
    reason: str = ""


@dataclass
class Step:
    id: int
    goal: str
    success: str = ""  # how the verifier can tell the step is done
    worker: str = "screen"
    irreversible: bool = False
    status: str = PENDING
    attempts: int = 0
    result: str = ""  # last worker summary
    verdict: str = ""  # last verifier reason

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Step:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Plan:
    task_id: str
    request: str
    steps: list[Step] = field(default_factory=list)
    status: str = ACTIVE
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    replans: int = 0
    final: str = ""

    def next_step(self) -> Step | None:
        for s in self.steps:
            if s.status in (PENDING, RUNNING, FAILED):
                return s
        return None

    def done_steps(self) -> list[Step]:
        return [s for s in self.steps if s.status == DONE]

    def replace_remaining(self, new_steps: list[dict[str, Any]]) -> None:
        """Keep finished steps, drop the rest, append new ones (used by replanning)."""
        kept = [s for s in self.steps if s.status in (DONE, SKIPPED)]
        next_id = max((s.id for s in self.steps), default=0) + 1
        for i, d in enumerate(new_steps):
            kept.append(step_from_model(d, next_id + i))
        self.steps = kept

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Plan:
        steps = [Step.from_dict(s) for s in d.get("steps", [])]
        known = {f for f in cls.__dataclass_fields__} - {"steps"}
        return cls(steps=steps, **{k: v for k, v in d.items() if k in known})

    def to_markdown(self) -> str:
        marks = {PENDING: "[ ]", RUNNING: "[~]", DONE: "[x]", FAILED: "[!]", SKIPPED: "[-]"}
        lines = [f"# Task {self.task_id}", "", f"**Request:** {self.request}", "",
                 f"**Status:** {self.status}", ""]
        for s in self.steps:
            flag = " (irreversible)" if s.irreversible else ""
            lines.append(f"- {marks.get(s.status, '[?]')} {s.id}. {s.goal}{flag}  _(worker: {s.worker})_")
            if s.success:
                lines.append(f"  - success: {s.success}")
            if s.result:
                lines.append(f"  - result: {s.result}")
            if s.verdict:
                lines.append(f"  - verifier: {s.verdict}")
        if self.final:
            lines += ["", f"**Result:** {self.final}"]
        return "\n".join(lines) + "\n"


_IRREVERSIBLE_WORDS = re.compile(
    r"(?i)\b(send|sends|sent|email|reply|post|publish|tweet|buy|purchase|order|pay|checkout|check out|"
    r"transfer|donate|subscribe|delete|remove|erase|trash|wipe|format|uninstall|overwrite|submit|sign up|"
    r"book|reserve|cancel|unsubscribe|password)\b"
    # settings, accounts and permissions only count when something is changed, not when a page is opened
    r"|\b(change|changes|changing|turn on|turn off|switch on|switch off|enable|disable|reset|modify|update|"
    r"grant|revoke|allow|deny|set)\b.*\b(settings?|account|permissions?|privacy|security|password)\b"
    r"|\b(settings?|account|permissions?|privacy|security)\b.*\b(change|turn on|turn off|enable|disable|"
    r"reset|modify|grant|revoke)\b")


def looks_irreversible(text: str) -> bool:
    """Fail-closed backstop for the model's irreversible flag (weak models often omit it)."""
    return bool(_IRREVERSIBLE_WORDS.search(text or ""))


def normalise_steps(raw: Any) -> list[Any]:
    """The model's steps as a list, whether it sent a list, a JSON string or one string."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [raw]
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [d for d in raw if step_from_model(d, 0).goal]


def step_from_model(d: Any, step_id: int) -> Step:
    """Build a Step from whatever shape the model produced."""
    if not isinstance(d, dict):
        goal = str(d).strip()
        return Step(id=step_id, goal=goal, irreversible=looks_irreversible(goal))
    goal = str(d.get("goal") or d.get("description") or d.get("task") or d.get("step") or "").strip()
    success = str(d.get("success") or d.get("success_criterion") or d.get("check") or "").strip()
    irr = d.get("irreversible", False)
    if isinstance(irr, str):
        irr = irr.strip().lower() in ("true", "yes", "1")
    worker = str(d.get("worker") or "screen").strip().lower()
    return Step(id=step_id, goal=goal, success=success, worker=worker,
                irreversible=bool(irr) or looks_irreversible(goal))


# -- persistence -------------------------------------------------------------------------------------

def state_dir() -> Path:
    """Where task folders live: FREEFALL_STATE_DIR, else the config dir."""
    env = os.environ.get("FREEFALL_STATE_DIR")
    if env:
        return Path(env)
    from ..config import config_dir

    return config_dir()


_SECRETISH = re.compile(
    r"(?i)\b(password|passwd|passcode|pin|token|secret|api[_-]?key|card number|cvv|cvc)"
    r"(?:\s+is\s+|\s*[:=]\s*)['\"]?[^\s'\"]+['\"]?")
_TYPE_INTO_SECRET = re.compile(
    r"(?i)\btype\s+(['\"])[^'\"]+\1(?=[^.\n]*\b(password|passcode|pin|card|cvv|token)\b)")


def redact(text: str) -> str:
    text = _TYPE_INTO_SECRET.sub("type [redacted]", text)
    return _SECRETISH.sub(lambda m: m.group(1) + "=[redacted]", text)


def _redacted(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: _redacted(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redacted(v) for v in obj]
    return obj


class TaskStore:
    """<state>/tasks/<task-id>/{plan.json, plan.md, memory.md, log.jsonl}"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else state_dir() / "tasks"

    def new_id(self) -> str:
        return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

    def dir(self, task_id: str) -> Path:
        if not re.fullmatch(r"[\w.-]+", task_id):
            raise ValueError(f"bad task id {task_id!r}")
        return self.root / task_id

    def save(self, plan: Plan) -> None:
        d = self.dir(plan.task_id)
        d.mkdir(parents=True, exist_ok=True)
        plan.updated = time.time()
        tmp = d / "plan.json.tmp"
        tmp.write_text(json.dumps(_redacted(plan.to_dict()), indent=2), encoding="utf-8")
        tmp.replace(d / "plan.json")  # atomic: a crash never leaves half a plan
        (d / "plan.md").write_text(redact(plan.to_markdown()), encoding="utf-8")

    def load(self, task_id: str) -> Plan:
        p = self.dir(task_id) / "plan.json"
        if not p.exists():
            raise FileNotFoundError(f"no saved task {task_id!r} in {self.root}")
        return Plan.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def log(self, task_id: str, event: str, **data: Any) -> None:
        d = self.dir(task_id)
        d.mkdir(parents=True, exist_ok=True)
        rec = {"t": round(time.time(), 3), "event": event,
               **_redacted(data)}
        with open(d / "log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")

    def list(self) -> list[Plan]:
        if not self.root.exists():
            return []
        plans = []
        for d in self.root.iterdir():
            try:
                plans.append(self.load(d.name))
            except (OSError, ValueError, json.JSONDecodeError, TypeError):
                continue
        return sorted(plans, key=lambda p: p.updated, reverse=True)

    def latest_unfinished(self) -> Plan | None:
        for p in self.list():
            if p.status != FINISHED and p.status != ABANDONED:
                return p
        return None
