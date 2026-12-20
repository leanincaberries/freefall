"""HermesEngine against a scripted ACP agent (tests/e2e/fake_acp_agent.py). No Hermes, no model."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from freefall.config import Config, apply_overrides
from freefall.engines import make_engine
from freefall.engines.hermes import HermesEngine, choose_option, permission_label

FAKE = [sys.executable, str(Path(__file__).parent / "e2e" / "fake_acp_agent.py")]


def engine(confirm=None, **hermes_cfg):
    cfg = Config()
    cfg.data["hermes"].update(hermes_cfg)
    events: list[tuple[str, dict]] = []
    e = HermesEngine(cfg, emit=lambda k, d: events.append((k, d)), confirm=confirm, command=FAKE)
    return e, events


@pytest.fixture
def made():
    created = []

    def make(*a, **k):
        e, ev = engine(*a, **k)
        created.append(e)
        return e, ev

    yield make
    for e in created:
        e.close()


def kinds(events):
    return [k for k, _ in events]


def test_streams_reply_and_drives_the_ui_events(made):
    e, events = made()
    assert e.run("hello") == "Hello from fake Hermes."
    assert kinds(events)[0] == "control" and kinds(events)[-1] == "done"
    assert ("assistant", {"text": "Hello from fake Hermes."}) in events
    assert events[-1][1]["reason"] == "done"
    assert e.info()["model"] == "fake-hermes 0.0.1" and e.info()["engine"] == "hermes"


def test_session_is_reused_and_reset_starts_a_new_one(made):
    e, _ = made()
    e.run("hello")
    first = e.session_id
    e.run("hello")
    assert e.session_id == first
    e.reset()
    e.run("hello")
    assert e.session_id != first


@pytest.mark.parametrize("answer,chosen", [("yes", "ok1"), ("always", "okA"), ("no", "no1")])
def test_permission_goes_to_the_confirm_card(made, answer, chosen):
    asked = []
    e, events = made(confirm=lambda call, label: asked.append((call, label)) or answer)
    out = e.run("click send")
    assert out == f"permission={chosen}"
    call, label = asked[0]
    assert label == "Hermes wants to: Click Send (click)"
    assert call.name == "hermes_permission" and call.arguments == {"action": "click", "element": 14}
    assert any(k == "action" and d["label"] == "Click Send" for k, d in events)


def test_no_confirm_callback_means_deny(made):
    e, _ = made(confirm=None)
    assert e.run("click send") == "permission=no1"


def test_stop_cancels_the_turn(made):
    e, events = made()
    t = threading.Thread(target=e.run, args=("slow task",))
    t.start()
    time.sleep(1.0)
    e.stop()
    t.join(15)
    assert not t.is_alive()
    assert events[-1] == ("done", {"text": "Stopped.", "reason": "stopped"})


def test_client_side_file_requests_are_refused(made):
    e, _ = made()
    assert e.run("files please") == "fs_error=-32601"


def test_plan_and_failed_tool_are_shown(made):
    e, events = made()
    e.run("plan it")
    plan = [d for k, d in events if k == "plan"][0]
    assert [(s["goal"], s["status"]) for s in plan["steps"]] == [("Open Notes", "done"), ("Type hello", "pending")]
    e.run("fail")
    assert any(k == "action_result" and "no such app" in d["result"] for k, d in events)


def test_missing_hermes_is_a_clear_error():
    cfg = Config()
    events = []
    e = HermesEngine(cfg, emit=lambda k, d: events.append((k, d)), command=["definitely-not-hermes-xyz", "acp"])
    out = e.run("hello")
    assert "not found on PATH" in out and events[-1][1]["reason"] == "error"


def test_guide_mode_is_not_sent_to_hermes(made):
    e, _ = made()
    e.set_mode("guide")
    assert "Guide mode with Hermes isn't ready" in e.run("show me")
    assert e.client is None  # never started Hermes


def test_choose_option_never_allows_on_no():
    opts = [{"optionId": "a", "kind": "allow_once"}, {"optionId": "A", "kind": "allow_always"}]
    assert choose_option(opts, "no") == {"outcome": {"outcome": "cancelled"}}
    assert choose_option(opts, "garbage") == {"outcome": {"outcome": "cancelled"}}
    assert choose_option([{"optionId": "A", "kind": "allow_always"}], "yes") == {"outcome": {"outcome": "cancelled"}}
    assert choose_option(opts, "yes")["outcome"]["optionId"] == "a"


def test_permission_label_shapes():
    assert permission_label({"toolCall": {"title": "Run", "rawInput": {"command": "ls -la"}}}) == \
        "Hermes wants to: Run (ls -la)"
    assert permission_label({}) == "Hermes wants to: an action"


def test_make_engine_and_cli_override():
    cfg = Config()
    apply_overrides(cfg, engine="hermes")
    assert isinstance(make_engine(cfg), HermesEngine)
    cfg.agent["engine"] = "bogus"
    with pytest.raises(ValueError):
        make_engine(cfg)


def test_panel_attributes_exist():
    import re

    import freefall.ui.app as app_mod

    used = set(re.findall(r"self\.agent\.(\w+)", Path(app_mod.__file__).read_text()))
    e, _ = engine()
    assert not {a for a in used if not hasattr(e, a)}


def test_terminal_mode_end_to_end(tmp_path):
    import subprocess

    cfg = tmp_path / "config.toml"
    cmd = " ".join(f'"{c}"' for c in FAKE)
    cfg.write_text(f"[agent]\nengine = \"hermes\"\n\n[hermes]\ncommand = '{cmd}'\ncwd = \"{tmp_path}\"\n")
    r = subprocess.run([sys.executable, "-m", "freefall", "run", "--config", str(cfg), "hello"],
                       capture_output=True, text=True, timeout=60)
    assert "Hello from fake Hermes." in r.stdout, r.stdout + r.stderr
    assert "Hermes Agent via" in r.stdout
