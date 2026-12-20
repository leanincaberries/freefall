"""Coordinator, verifier and plan files, with a scripted fake model and fake workers."""

from __future__ import annotations

import json

import pytest
from PIL import Image

from freefall.actions import Stopped, UserTookOver
from freefall.config import Config
from freefall.llm import Reply, ToolCall
from freefall.orchestrator.coordinator import COORDINATOR_TOOL_NAMES, Coordinator
from freefall.orchestrator.memory import Memory
from freefall.orchestrator.plan import (
    DONE, FINISHED, PENDING, STOPPED, WAITING, Plan, Step, StepResult, TaskStore, Verdict, redact,
    step_from_model,
)
from freefall.orchestrator.verifier import Verifier, parse_verdict
from freefall.orchestrator.workers.base import WorkerContext
from freefall.orchestrator.workers.screen import ScreenWorker, step_prompt
from freefall.screen import Frame
from freefall.tools import ACTION_TOOLS


def call(name, **args):
    return ToolCall(id=f"c_{name}", name=name, arguments=args)


class FakeLLM:
    """Returns scripted replies in order and records what it was asked."""

    model, base_url, tool_mode = "fake", "http://fake", "native"

    def __init__(self, *replies: Reply):
        self.replies = list(replies)
        self.requests: list[tuple[list[dict], list[str]]] = []

    def complete(self, messages, tools):
        self.requests.append((messages, [t["function"]["name"] for t in tools]))
        if not self.replies:
            raise AssertionError("FakeLLM ran out of replies")
        return self.replies.pop(0)


def reply(*calls: ToolCall, text: str = "") -> Reply:
    return Reply(text=text, tool_calls=list(calls), native=True, message={"role": "assistant"})


class FakeWorker:
    name = "screen"

    def __init__(self, *results: StepResult | Exception):
        self.results = list(results)
        self.calls: list[tuple[Step, WorkerContext]] = []

    def run(self, step, ctx):
        self.calls.append((step, ctx))
        r = self.results.pop(0) if self.results else StepResult("finished", f"did {step.goal}")
        if isinstance(r, Exception):
            raise r
        return r


class FakeVerifier:
    def __init__(self, *verdicts: bool):
        self.verdicts = list(verdicts)
        self.checked: list[tuple[Step, StepResult]] = []

    def check(self, step, result):
        self.checked.append((step, result))
        ok = self.verdicts.pop(0) if self.verdicts else True
        return Verdict(ok, "looks right" if ok else "the window is not open")


def frame():
    return Frame(image=Image.new("RGB", (64, 40)), left=0, top=0, width=64, height=40, space="pixels")


def make(tmp_path, llm, worker=None, verifier=None, confirm=None, **agent_cfg):
    cfg = Config()
    cfg.agent.update(agent_cfg)
    events: list[tuple[str, dict]] = []
    c = Coordinator(cfg, emit=lambda k, d: events.append((k, d)), confirm=confirm, llm=llm,
                    workers={"screen": worker or FakeWorker()}, verifier=verifier or FakeVerifier(),
                    capture=frame, store=TaskStore(tmp_path))
    return c, events


PLAN2 = call("make_plan", steps=[{"goal": "Open Notes", "success": "Notes is in front"},
                                 {"goal": "Type hello", "success": "the note says hello"}])


# -- plan files ------------------------------------------------------------------------------------------
def test_plan_roundtrip_and_markdown(tmp_path):
    store = TaskStore(tmp_path)
    plan = Plan(task_id="t1", request="do it", steps=[Step(1, "Open Notes", "Notes open"),
                                                      Step(2, "Send it", irreversible=True)])
    plan.steps[0].status = DONE
    store.save(plan)
    loaded = store.load("t1")
    assert loaded == plan
    md = (tmp_path / "t1" / "plan.md").read_text()
    assert "[x] 1. Open Notes" in md and "(irreversible)" in md
    assert loaded.next_step().id == 2


def test_task_ids_cannot_escape_the_store(tmp_path):
    with pytest.raises(ValueError):
        TaskStore(tmp_path).dir("../etc")


def test_step_from_model_shapes():
    assert step_from_model("Open Safari", 1).goal == "Open Safari"
    s = step_from_model({"description": "Delete file", "check": "gone", "irreversible": "yes"}, 2)
    assert (s.goal, s.success, s.irreversible, s.worker) == ("Delete file", "gone", True, "screen")


def test_replace_remaining_keeps_done_steps():
    plan = Plan("t", "r", [Step(1, "a", status=DONE), Step(2, "b", status="failed"), Step(3, "c")])
    plan.replace_remaining([{"goal": "x", "success": "y"}])
    assert [(s.id, s.goal, s.status) for s in plan.steps] == [(1, "a", DONE), (4, "x", PENDING)]


def test_memory_and_redaction(tmp_path):
    m = Memory(tmp_path / "memory.md")
    m.add("the password: hunter2 was typed")
    m.add("Notes is open")
    m.add("Notes is open")
    assert "hunter2" not in (tmp_path / "memory.md").read_text()
    assert Memory(tmp_path / "memory.md").items == m.items and len(m.items) == 2
    m.add("go faster", source="user")
    assert m.render("user") == "- go faster" and "Notes is open" not in m.render("user")
    assert redact("api_key=sk-123 ok") == "api_key=[redacted] ok"


# -- verifier ----------------------------------------------------------------------------------------------
def test_parse_verdict_fails_closed():
    assert parse_verdict([call("verdict", passed=True, reason="open")], "") == Verdict(True, "open")
    assert parse_verdict([call("verdict", passed="false", reason="no")], "").passed is False
    assert parse_verdict([call("verdict", passed="maybe")], "").passed is False
    assert parse_verdict([], "PASS: the window is open").passed is True
    assert parse_verdict([], "No, it is not open").passed is False
    assert parse_verdict([], "I think so?").passed is False
    assert parse_verdict([call("click", x=1, y=2)], "").passed is False


def test_verifier_sees_criterion_not_worker_claim():
    llm = FakeLLM(reply(call("verdict", passed=True, reason="Notes is in front")))
    v = Verifier(llm, frame).check(Step(1, "Open Notes", "Notes is in front"),
                                   StepResult("finished", "I CLAIM SUCCESS"))
    assert v.passed
    messages, tools = llm.requests[0]
    assert tools == ["verdict"]
    sent = json.dumps(messages)
    assert "Notes is in front" in sent and "I CLAIM SUCCESS" not in sent and "image_url" in sent


# -- coordinator ---------------------------------------------------------------------------------------------
def test_coordinator_never_gets_action_tools(tmp_path):
    assert not COORDINATOR_TOOL_NAMES & {t["function"]["name"] for t in ACTION_TOOLS}
    llm = FakeLLM(reply(call("click", x=1, y=2)), reply(call("answer", message="It's a dialog.")))
    c, _ = make(tmp_path, llm)
    assert c.run("what is this?") == "It's a dialog."
    for _, tools in llm.requests:
        assert "click" not in tools
    assert "cannot operate" in json.dumps(llm.requests[1][0])


def test_happy_path_plans_runs_verifies_and_saves(tmp_path):
    worker, verifier = FakeWorker(), FakeVerifier(True, True)
    c, events = make(tmp_path, FakeLLM(reply(PLAN2)), worker, verifier)
    out = c.run("write hello in notes")
    assert out == "Done: write hello in notes"
    assert [s.goal for s, _ in worker.calls] == ["Open Notes", "Type hello"]
    assert len(verifier.checked) == 2
    kinds = [k for k, _ in events]
    assert kinds[0] == "control" and kinds[-1] == "done" and "plan" in kinds
    saved = TaskStore(tmp_path).list()[0]
    assert saved.status == FINISHED and all(s.status == DONE for s in saved.steps)
    assert "Step 1 done" in (tmp_path / saved.task_id / "memory.md").read_text()
    assert c.plan is None  # a finished task is not continued by the next message


def test_failed_check_retries_with_feedback_then_replans(tmp_path):
    worker = FakeWorker()
    verifier = FakeVerifier(False, False, True)
    llm = FakeLLM(reply(call("make_plan", steps=[{"goal": "Open Notes", "success": "Notes in front"}])),
                  reply(call("revise_plan", steps=[{"goal": "Open Notes from the Dock", "success": "Notes in front"}])))
    c, _ = make(tmp_path, llm, worker, verifier)
    c.run("open notes")
    goals = [(s.goal, ctx.feedback) for s, ctx in worker.calls]
    assert goals == [("Open Notes", ""), ("Open Notes", "the window is not open"), ("Open Notes from the Dock", "")]
    assert llm.requests[1][1] == ["revise_plan", "ask_user", "finish"]
    assert "failed 2 times" in json.dumps(llm.requests[1][0])


def test_replans_are_capped(tmp_path):
    revise = reply(call("revise_plan", steps=[{"goal": "try again", "success": "s"}]))
    llm = FakeLLM(reply(call("make_plan", steps=[{"goal": "a", "success": "s"}])), revise, revise)
    c, _ = make(tmp_path, llm, FakeWorker(), FakeVerifier(*[False] * 10), max_replans=2, step_retries=0)
    out = c.run("x")
    assert "couldn't get this done" in out
    assert TaskStore(tmp_path).list()[0].status == STOPPED


def test_irreversible_step_needs_confirmation(tmp_path):
    plan = call("make_plan", steps=[{"goal": "Send the email", "success": "sent", "irreversible": True}])
    asked = []
    worker = FakeWorker()
    c, _ = make(tmp_path, FakeLLM(reply(plan)), worker,
                confirm=lambda tc, label: asked.append(label) or "no")
    out = c.run("send it")
    assert asked == ["Allow: Send the email"] and worker.calls == []
    assert "declined" in out and c.plan.status == WAITING
    # no confirm callback at all (headless): never run it unasked
    c2, _ = make(tmp_path, FakeLLM(reply(plan)), worker2 := FakeWorker())
    c2.run("send it")
    assert worker2.calls == []


def test_blocked_worker_asks_user_and_answer_continues(tmp_path):
    worker = FakeWorker(StepResult("blocked", question="Which account?"))
    llm = FakeLLM(reply(call("make_plan", steps=[{"goal": "Log in", "success": "logged in"}])),
                  reply(call("revise_plan", steps=[{"goal": "Log in as work", "success": "logged in"}])))
    c, _ = make(tmp_path, llm, worker)
    assert c.run("log in") == "Which account?"
    assert c.plan.status == WAITING
    c.run("the work one")
    assert [s.goal for s, _ in worker.calls] == ["Log in", "Log in as work"]
    assert "the work one" in json.dumps(llm.requests[1][0])
    assert TaskStore(tmp_path).list()[0].status == FINISHED


@pytest.mark.parametrize("exc,reason", [(Stopped(), "stopped"), (UserTookOver(), "paused")])
def test_stop_and_takeover_pause_the_plan(tmp_path, exc, reason):
    c, events = make(tmp_path, FakeLLM(reply(PLAN2)), FakeWorker(exc))
    c.run("x")
    assert events[-1] == ("done", {"text": events[-1][1]["text"], "reason": reason})
    saved = TaskStore(tmp_path).list()[0]
    assert saved.status == STOPPED and saved.steps[0].status == "failed"


def test_resume_from_disk_skips_done_steps(tmp_path):
    store = TaskStore(tmp_path)
    plan = Plan("t9", "two things", [Step(1, "first", "ok", status=DONE), Step(2, "second", "ok")],
                status=STOPPED)
    store.save(plan)
    worker = FakeWorker()
    llm = FakeLLM(reply(call("revise_plan", steps=[{"goal": "second", "success": "ok"}])))
    c, _ = make(tmp_path, llm, worker)
    c.load("t9")
    c.run("Continue the task.")
    assert [s.goal for s, _ in worker.calls] == ["second"]
    assert store.load("t9").status == FINISHED


def test_unplannable_model_falls_back_to_one_step(tmp_path):
    worker = FakeWorker()
    llm = FakeLLM(reply(call("click", x=1, y=1)), reply(call("click", x=1, y=1)))
    c, _ = make(tmp_path, llm, worker)
    c.run("open the calculator")
    assert [s.goal for s, _ in worker.calls] == ["open the calculator"]


def test_plain_text_answer_needs_no_plan(tmp_path):
    worker = FakeWorker()
    c, _ = make(tmp_path, FakeLLM(reply(text="That's the Finder.")), worker)
    assert c.run("what app is this?") == "That's the Finder." and worker.calls == []


# -- screen worker ----------------------------------------------------------------------------------------------
class FakeAgent:
    def __init__(self, outcome, text):
        self.outcome, self.text, self.prompts = outcome, text, []

    def run_step(self, goal, max_steps=None):
        self.prompts.append((goal, max_steps))
        return self.outcome, self.text


@pytest.mark.parametrize("outcome,status", [("finish", "finished"), ("answer", "finished"),
                                            ("ask_user", "blocked"), ("max_steps", "failed")])
def test_screen_worker_maps_outcomes(outcome, status):
    agent = FakeAgent(outcome, "msg")
    r = ScreenWorker(agent).run(Step(1, "Open Notes", "Notes in front"),
                                WorkerContext("req", "- fact", feedback="not open", budget=7))
    assert r.status == status
    prompt, budget = agent.prompts[0]
    assert budget == 7 and "Open Notes" in prompt and "Notes in front" in prompt and "not open" in prompt


def test_step_prompt_omits_empty_memory():
    assert "Known so far" not in step_prompt(Step(1, "g"), WorkerContext("r", "(nothing yet)"))


# -- review follow-ups ---------------------------------------------------------------------------------------
def test_coordinator_has_everything_the_panel_reads_from_agent(tmp_path):
    import re as _re
    from pathlib import Path

    import freefall.ui.app as app_mod

    used = set(_re.findall(r"self\.agent\.(\w+)", Path(app_mod.__file__).read_text()))
    c, _ = make(tmp_path, FakeLLM())
    missing = {a for a in used if not hasattr(c, a)}
    assert not missing, f"Coordinator lacks {missing}"


def test_secrets_never_reach_plan_files(tmp_path):
    plan = call("make_plan", steps=[{"goal": "Type 'hunter2' into the password field", "success": "typed"}])
    c, _ = make(tmp_path, FakeLLM(reply(plan)), FakeWorker(StepResult("finished", "entered password: hunter2")),
                confirm=lambda tc, label: "yes")
    c.run("log in, my password is hunter2")
    d = next(tmp_path.iterdir())
    for f in ("plan.json", "plan.md", "memory.md", "log.jsonl"):
        assert "hunter2" not in (d / f).read_text(), f


def test_unstructured_or_unflagged_risky_steps_still_ask():
    assert step_from_model("Send the email to Bob", 1).irreversible
    assert step_from_model({"goal": "Delete old.txt", "success": "gone", "irreversible": False}, 1).irreversible
    assert not step_from_model({"goal": "Open Notes", "success": "open"}, 1).irreversible


def test_model_that_tries_to_act_with_text_is_not_an_answer(tmp_path):
    worker = FakeWorker()
    llm = FakeLLM(reply(call("click", x=1, y=1), text="I'll click it"),
                  reply(call("click", x=1, y=1), text="Clicking Calculator"))
    c, _ = make(tmp_path, llm, worker)
    c.run("open the calculator")
    assert [s.goal for s, _ in worker.calls] == ["open the calculator"]


def test_new_request_after_stop_starts_a_new_task(tmp_path):
    llm = FakeLLM(reply(PLAN2), reply(call("answer", message="It's 3pm.")))
    c, _ = make(tmp_path, llm, FakeWorker(Stopped()))
    c.run("write hello in notes")
    assert c.run("what time is it?") == "It's 3pm."
    assert "make_plan" in llm.requests[1][1]  # planned fresh, not a replan of the stopped task


def test_continue_after_stop_resumes(tmp_path):
    llm = FakeLLM(reply(PLAN2), reply(call("revise_plan", steps=[{"goal": "Type hello", "success": "s"}])))
    worker = FakeWorker(Stopped())
    c, _ = make(tmp_path, llm, worker)
    c.run("write hello in notes")
    c.run("continue")
    assert llm.requests[1][1][0] == "revise_plan"
    assert [s.goal for s, _ in worker.calls] == ["Open Notes", "Type hello"]


def test_stop_during_confirmation_is_a_stop(tmp_path):
    plan = call("make_plan", steps=[{"goal": "Send it", "success": "sent", "irreversible": True}])
    holder = {}

    def confirm(tc, label):
        holder["c"].stop()
        return "no"

    c, events = make(tmp_path, FakeLLM(reply(plan)), confirm=confirm)
    holder["c"] = c
    c.run("send")
    assert events[-1][1]["reason"] == "stopped"


def test_stop_during_verification_stops(tmp_path):
    class StoppingVerifier:
        def check(self, step, result):
            raise Stopped()

    c, events = make(tmp_path, FakeLLM(reply(PLAN2)), verifier=StoppingVerifier())
    c.run("x")
    assert events[-1][1]["reason"] == "stopped"


def test_retried_irreversible_step_asks_again(tmp_path):
    plan = call("make_plan", steps=[{"goal": "Send it", "success": "sent", "irreversible": True}])
    asked = []
    c, _ = make(tmp_path, FakeLLM(reply(plan)), verifier=FakeVerifier(False, True),
                confirm=lambda tc, label: asked.append(label) or "yes")
    c.run("send")
    assert len(asked) == 2


def test_replan_accepts_steps_as_json_string(tmp_path):
    llm = FakeLLM(reply(call("make_plan", steps=[{"goal": "a", "success": "s"}])),
                  reply(call("revise_plan", steps='[{"goal": "b", "success": "s"}]')))
    worker = FakeWorker()
    c, _ = make(tmp_path, llm, worker, FakeVerifier(False, False, True))
    c.run("x")
    assert worker.calls[-1][0].goal == "b"


def test_agent_run_step_restores_state_and_reports_outcome(monkeypatch):
    import types

    import freefall.actions as actions
    from freefall.agent import Agent

    fake_pg = types.SimpleNamespace(FAILSAFE=True, PAUSE=0, position=lambda: (5, 5),
                                    FailSafeException=RuntimeError)
    monkeypatch.setattr(actions, "import_pyautogui", lambda: fake_pg)
    llm = FakeLLM(reply(call("finish", message="opened it")))
    stop = __import__("threading").Event()
    agent = Agent(Config(), llm=llm, stop_event=stop)
    monkeypatch.setattr(agent.capturer, "capture", lambda cursor=None: frame())
    agent.history = [{"role": "user", "content": "earlier"}]
    agent.mode = "guide"
    assert agent.run_step("Open Notes", max_steps=3) == ("finish", "opened it")
    assert agent.history == [{"role": "user", "content": "earlier"}] and agent.mode == "guide"
    assert agent.stop_event is stop
    assert "click" in llm.requests[0][1]  # ran with do-mode tools
    stop.set()
    with pytest.raises(Stopped):
        agent.run_step("again")
