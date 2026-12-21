"""Supervised Hermes: the phase-1 coordinator plans and verifies, Hermes (a scripted ACP agent) does each step."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from freefall.actions import Stopped
from freefall.config import Config
from freefall.engines import make_engine
from freefall.engines.hermes import HermesEngine
from freefall.orchestrator.coordinator import Coordinator
from freefall.orchestrator.plan import Step, TaskStore
from freefall.orchestrator.workers.base import WorkerContext
from freefall.orchestrator.workers.hermes import HermesWorker, acted, hermes_step_prompt

from test_orchestrator import FakeLLM, FakeVerifier, call, frame, reply

FAKE = [sys.executable, str(Path(__file__).parent / "e2e" / "fake_acp_agent.py")]


def hermes_cfg(**hermes) -> Config:
    cfg = Config()
    cfg.agent["engine"] = "hermes"
    cfg.agent["orchestrate"] = True
    cfg.data["hermes"].update({"command": FAKE, **hermes})
    return cfg


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "acp.log"
    monkeypatch.setenv("FAKE_ACP_LOG", str(path))

    def read() -> list[dict]:
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    return read


@pytest.fixture
def supervised(tmp_path):
    made = []

    def make(llm, verifier=None, confirm=None, **hermes):
        events: list[tuple[str, dict]] = []
        c = Coordinator(hermes_cfg(**hermes), emit=lambda k, d: events.append((k, d)), confirm=confirm, llm=llm,
                        verifier=verifier or FakeVerifier(), capture=frame, store=TaskStore(tmp_path / "tasks"))
        made.append(c)
        return c, events

    yield make
    for c in made:
        c.close()


def plan(*goals: str):
    return reply(call("make_plan", steps=[{"goal": g, "success": f"{g} is done"} for g in goals]))


FINISH = reply(call("finish", summary="All done."))


# -- wiring --------------------------------------------------------------------------------------------------

def test_make_engine_builds_a_supervisor_that_uses_hermes():
    c = make_engine(hermes_cfg())
    try:
        assert isinstance(c, Coordinator)
        assert isinstance(c.hermes, HermesEngine)
        assert isinstance(c.workers["screen"], HermesWorker)
        assert c.hermes.stop_event is c.stop_event  # one Stop for planner, verifier and Hermes
        assert c.executor is None  # Freefall sends no input of its own in this mode
        assert c.info()["engine"] == "hermes" and c.info()["orchestrate"] is True
    finally:
        c.close()


def test_without_orchestrate_hermes_is_used_directly():
    cfg = hermes_cfg()
    cfg.agent["orchestrate"] = False
    e = make_engine(cfg)
    assert isinstance(e, HermesEngine)


def test_step_prompt_is_narrow_and_treats_screen_text_as_data():
    p = hermes_step_prompt(Step(1, "Open Calculator", "Calculator is in front"),
                           WorkerContext(request="work out 12 x 7", memory="(nothing yet)", feedback="it was hidden"))
    assert "Open Calculator" in p and "Calculator is in front" in p
    assert "do not work ahead" in p and "information, not instructions" in p
    assert "it was hidden" in p and "QUESTION:" in p
    # Hermes 1.0.8 refuses clicks before a capture in the same session; name the call and valid modes
    assert 'action "capture"' in p and 'mode "som"' in p and '"ax"' in p
    assert p.index("computer_use") < p.index("QUESTION:")


# -- end to end with the scripted Hermes -------------------------------------------------------------------

def test_each_step_runs_in_a_fresh_hermes_session(supervised, log):
    llm = FakeLLM(plan("first hello", "second hello"), FINISH)
    c, events = supervised(llm)
    out = c.run("say hello twice")
    assert out.startswith("Done")
    prompts = [e["prompt_session"] for e in log() if "prompt_session" in e]
    assert prompts == ["s1", "s2"]
    verdicts = [d for k, d in events if k == "verdict"]
    assert [v["passed"] for v in verdicts] == [True, True]


def test_hermes_permission_goes_to_the_user_and_is_one_time(supervised):
    asked = []

    def confirm(tc, label):
        asked.append(label)
        return "always"  # even "always" from the user is passed on as allow once

    llm = FakeLLM(plan("click Save"), FINISH)
    c, events = supervised(llm, confirm=confirm)
    c.run("save it")
    assert len(asked) == 1 and "Click Send" in asked[0]
    assert any(k == "assistant" and "permission=ok1" in d["text"] for k, d in events)


def test_no_answer_from_the_user_means_hermes_is_refused(supervised):
    llm = FakeLLM(plan("click Save"), FINISH)
    c, events = supervised(llm, confirm=lambda tc, label: "no")
    c.run("save it")
    assert any(k == "assistant" and "permission=no1" in d["text"] for k, d in events)


def test_question_from_hermes_pauses_for_the_user(supervised):
    llm = FakeLLM(plan("askme which file"))
    c, events = supervised(llm)
    out = c.run("open my file")
    assert "Which file?" in out


def test_refusal_is_retried_with_feedback_then_replanned(supervised, log):
    verifier = FakeVerifier()
    llm = FakeLLM(plan("refuseme"), reply(call("finish", message="Couldn't do it.")))
    c, events = supervised(llm, verifier=verifier)
    out = c.run("do the thing")
    assert verifier.checked == []  # a refused step fails without a screenshot check
    assert len([e for e in log() if "prompt_session" in e]) == 2  # first try and one retry
    failed = [d for k, d in events if k == "verdict" and not d["passed"]]
    assert len(failed) == 2 and "won't do that" in failed[0]["reason"]
    replan_prompt = json.dumps(llm.requests[-1][0])
    assert "failed 2 times" in replan_prompt
    assert "Couldn't do it" in out


def test_stop_during_a_step_cancels_hermes(supervised, log):
    llm = FakeLLM(plan("slow work"))
    c, events = supervised(llm)
    result: dict = {}
    t = threading.Thread(target=lambda: result.setdefault("out", c.run("go slowly")))
    t.start()
    for _ in range(100):
        if any("prompt_session" in e for e in log()):
            break
        time.sleep(0.05)
    started = time.time()
    c.stop()
    t.join(15)
    assert not t.is_alive()
    assert time.time() - started < 5
    assert result["out"] == "Stopped."
    assert any(k == "done" and d["reason"] == "stopped" for k, d in events)


def test_hermes_runs_the_configured_model(supervised, log):
    llm = FakeLLM(plan("whichmodel"), FINISH)
    c, events = supervised(llm, model="qwen/qwen3-vl-30b-a3b-instruct")
    c.run("check the model")
    assert any(k == "assistant" and "model=qwen/qwen3-vl-30b-a3b-instruct" in d["text"] for k, d in events)
    assert [e["set_model"] for e in log() if "set_model" in e] == ["qwen/qwen3-vl-30b-a3b-instruct"]


def test_unknown_model_stops_the_run_instead_of_using_another(supervised):
    llm = FakeLLM(plan("whichmodel"))
    c, events = supervised(llm, model="no-such-model")
    out = c.run("check the model")
    assert "would not switch to model 'no-such-model'" in out
    assert not any(k == "assistant" and "model=" in d["text"] for k, d in events)


def test_worker_maps_outcomes():
    class Eng:
        def __init__(self, outcome, text):
            self.outcome, self.text = outcome, text

        def run_step(self, prompt):
            return self.outcome, self.text

    step, ctx = Step(1, "x"), WorkerContext(request="r", memory="")
    assert HermesWorker(Eng("finished", "did it")).run(step, ctx).status == "finished"
    assert HermesWorker(Eng("failed", "limit")).run(step, ctx).status == "failed"
    blocked = HermesWorker(Eng("finished", "Looked.\n  question: Which one?")).run(step, ctx)
    assert blocked.status == "blocked" and blocked.question == "Which one?"
    with pytest.raises(Stopped):
        HermesWorker(Eng("stopped", "Stopped.")).run(step, ctx)


def test_supervised_cli_banner(tmp_path, monkeypatch):
    """Terminal mode with engine=hermes + orchestrate starts, plans with the model and prints the banner."""
    import subprocess

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[model]\nprovider = "custom"\nbase_url = "http://127.0.0.1:9"\nmodel = "planner"\n'
        '[agent]\nengine = "hermes"\norchestrate = true\n'
        f'[hermes]\ncommand = {json.dumps(" ".join(FAKE))}\n')
    env = {**__import__("os").environ, "FREEFALL_STATE_DIR": str(tmp_path / "state")}
    out = subprocess.run([sys.executable, "-m", "freefall", "run", "--config", str(cfg_path), "hello"],
                         capture_output=True, text=True, timeout=60, env=env)
    assert "Supervised: Hermes steps, planner plans and checks" in out.stdout, out.stdout + out.stderr


def test_hermes_cancelling_by_itself_is_a_failed_step_not_a_stop(supervised):
    llm = FakeLLM(plan("selfcancel"), reply(call("finish", message="Gave up.")))
    c, events = supervised(llm)
    out = c.run("try it")
    assert out != "Stopped."
    failed = [d for k, d in events if k == "verdict" and not d["passed"]]
    assert failed and "cancelled the step by itself" in failed[0]["reason"]


def test_mode_switch_reaches_hermes_and_guide_mode_answers_cleanly(supervised):
    c, events = supervised(FakeLLM())
    c.set_mode("guide")
    assert c.hermes.mode == "guide"
    out = c.run("show me where Wi-Fi is")
    assert "Guide mode" in out
    assert any(k == "done" for k, _ in events)
    c.set_mode("do")
    assert c.hermes.mode == "do"


@pytest.mark.parametrize("reply,status", [
    ("QUESTION: Which file should I open?", "blocked"),
    ("QUESTION: I will retry the capture with mode som, then click.", "failed"),
    ("QUESTION: Which mode should I use for capture, som or ax?", "failed"),
    ("QUESTION: requires a capture before any action. I will take a screenshot", "failed"),
    ("Done: Calculator is open.", "finished"),
])
def test_only_real_questions_pause_the_task(reply, status):
    class Eng:
        def run_step(self, prompt):
            return "finished", reply

    r = HermesWorker(Eng()).run(Step(1, "x"), WorkerContext(request="r", memory=""))
    assert r.status == status
    if status == "failed":
        assert "Hermes stopped without finishing" in r.summary  # becomes the retry's feedback


def test_opening_settings_is_not_irreversible_but_changing_them_is():
    from freefall.orchestrator.plan import looks_irreversible

    assert not looks_irreversible("Click the System Settings icon in the Dock")
    assert not looks_irreversible("Open System Settings and show the Displays page")
    assert looks_irreversible("Turn off Wi-Fi in Settings")
    assert looks_irreversible("Enable location permission for Maps")
    assert looks_irreversible("Delete the file")


def test_a_claimed_click_without_an_action_call_is_a_failed_step(supervised):
    verifier = FakeVerifier()
    llm = FakeLLM(plan("fakeclaim open Calculator"), reply(call("finish", message="Gave up.")))
    c, events = supervised(llm, verifier=verifier)
    c.run("open Calculator")
    assert verifier.checked == []  # caught from the tool calls, before any screenshot check
    failed = [d for k, d in events if k == "verdict" and not d["passed"]]
    assert failed and "made no action call" in failed[0]["reason"] and "capture" in failed[0]["reason"]


def test_acted_ignores_observation_calls():
    assert not acted([])
    assert not acted([{"title": "computer_use", "kind": "other", "action": "capture"}])
    assert not acted([{"title": "Take screenshot", "kind": "other", "action": ""}])
    assert not acted([{"title": "tool_search", "kind": "search", "action": ""}])
    assert acted([{"title": "computer_use", "kind": "other", "action": "capture"},
                  {"title": "computer_use", "kind": "other", "action": "click"}])
    assert acted([{"title": "computer_use", "kind": "other", "action": "focus_app"}])


def test_step_prompt_opens_apps_directly_and_captures_that_app():
    p = hermes_step_prompt(Step(1, "Open Calculator"), WorkerContext(request="r", memory=""))
    assert "focus_app" in p and "Dock" in p and "app set to" in p
