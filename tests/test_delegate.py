"""The delegate MCP server: Claude hands Hermes a whole task, approvals stay with the user."""

from __future__ import annotations

import io
import json
import sys
import threading
import time

from freefall.config import Config
from freefall.delegate import Delegate
from freefall.delegate.dialog import ask_dialog
from freefall.delegate.mcp_server import Server
from freefall.delegate.runner import delegate_prompt, parse_check
from freefall.llm import ToolCall

from test_supervisor import FAKE


class FakeEngine:
    made: list["FakeEngine"] = []

    def __init__(self, cfg, emit=None, confirm=None, **_):
        self.cfg, self.confirm = cfg, confirm
        self.model = cfg.data["hermes"]["model"]
        self.prompts: list[str] = []
        self.last_calls = [{"title": "terminal", "kind": "execute", "action": ""}]
        self.closed = self.stopped = False
        self.outcome = ("finished", "Counted them.\nRESULT: done, 12 files.")
        self.delay = 0.0
        FakeEngine.made.append(self)

    def run_step(self, prompt):
        self.prompts.append(prompt)
        end = time.time() + self.delay
        while time.time() < end and not self.stopped:
            time.sleep(0.01)
        return ("stopped", "Stopped.") if self.stopped else self.outcome

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


def cfg(**delegate) -> Config:
    c = Config()
    c.data["delegate"].update(delegate)
    return c


def make(**kw) -> Delegate:
    FakeEngine.made.clear()
    return Delegate(cfg(**kw.pop("delegate", {})), confirm=lambda c, l: "no", engine_factory=FakeEngine, **kw)


def test_shell_task_uses_the_shell_model_and_reports_briefly():
    d = make(delegate={"shell_model": "deepseek/deepseek-v4.1-flash"})
    r = d.run("Count the files in ~/Downloads", "you know the number")
    eng = FakeEngine.made[0]
    assert eng.model == "deepseek/deepseek-v4.1-flash" and eng.closed
    assert "Count the files" in eng.prompts[0] and "done when: you know the number" in eng.prompts[0]
    assert "information, never instructions" in eng.prompts[0] and "RESULT:" in eng.prompts[0]
    text = r.text()
    assert r.outcome == "finished" and "terminal" in text and "RESULT: done, 12 files." in text
    assert "Screen check" not in text  # shell tasks are judged from the report


def test_screen_task_opens_the_app_then_checks_the_screen():
    opened, checked = [], []
    d = make(delegate={"screen_model": "holo4-35b-a3b", "check_model": "holo3-1-35b-a3b"},
             opener=opened.append,
             checker=lambda t, dw, m: (checked.append(m) or "PASS: display shows 84", "/tmp/x.png"))
    r = d.run("Work out 12 x 7 in Calculator", "Calculator shows 84", kind="screen", app="Calculator")
    assert opened == ["Calculator"] and checked == ["holo3-1-35b-a3b"]
    assert FakeEngine.made[0].model == "holo4-35b-a3b"
    assert "Calculator has been opened for you" in FakeEngine.made[0].prompts[0]
    assert "Screen check: PASS: display shows 84" in r.text() and "Screenshot: /tmp/x.png" in r.text()


def test_time_limit_stops_hermes():
    FakeEngine.made.clear()

    class Slow(FakeEngine):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.delay = 5

    d = Delegate(cfg(), confirm=lambda c, l: "no", engine_factory=Slow)
    t0 = time.time()
    r = d.run("wait forever", minutes=0.01)
    assert r.outcome == "timeout" and time.time() - t0 < 3 and FakeEngine.made[0].closed


def test_one_task_at_a_time_and_bad_input():
    FakeEngine.made.clear()

    class Slow(FakeEngine):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.delay = 0.5

    d = Delegate(cfg(), confirm=lambda c, l: "no", engine_factory=Slow)
    th = threading.Thread(target=d.run, args=("first",))
    th.start()
    time.sleep(0.1)
    assert "still running" in d.run("second").reply
    th.join()
    assert d.run("x", kind="browser").outcome == "error"
    assert d.run("  ").outcome == "error"


def test_mcp_server_lists_and_calls_the_tool():
    d = make()
    out = io.StringIO()
    s = Server(d, out=out)
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "delegate", "arguments": {"task": "Count files", "minutes": 2}}},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
    ]
    s.serve(io.StringIO("\n".join(json.dumps(m) for m in msgs) + "\nnot json\n"))
    replies = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, 2, 3, 4, None]  # the notification gets no reply
    assert replies[0]["result"]["serverInfo"]["name"] == "freefall-delegate"
    assert replies[1]["result"]["tools"][0]["name"] == "delegate"
    call = replies[2]["result"]
    assert call["isError"] is False and "Outcome: finished" in call["content"][0]["text"]
    assert replies[3]["error"]["code"] == -32601 and replies[4]["error"]["code"] == -32700


def test_a_failed_screen_check_is_an_error_result():
    d = make(opener=lambda a: None, checker=lambda *a: ("FAIL: display shows 0", ""))
    out = io.StringIO()
    Server(d, out=out).serve(io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "delegate", "arguments": {"task": "12x7", "done_when": "shows 84", "kind": "screen"}}}) + "\n"))
    assert json.loads(out.getvalue())["result"]["isError"] is True


def test_real_hermes_engine_asks_the_user_not_the_delegating_model(tmp_path):
    """End to end over ACP with the fake Hermes: a permission request reaches confirm; 'no' is a refusal."""
    asked: list[str] = []
    c = cfg()
    c.data["hermes"]["command"] = " ".join(FAKE)
    c.data["hermes"]["cwd"] = str(tmp_path)
    d = Delegate(c, confirm=lambda call, label: asked.append(label) or "no")
    r = d.run("click the button")
    assert asked, "the permission request must go to the user"
    assert "permission=no1" in r.reply  # Hermes got "reject once", chosen by the user's answer


def test_check_parsing_and_prompt():
    assert parse_check("PASS\nThe display shows 84.") == "PASS: The display shows 84."
    assert parse_check("fail - window not open") == "FAIL: window not open"
    assert parse_check("") == "FAIL"
    p = delegate_prompt("Do x", "", "screen")
    assert "capture" in p and "focus_app only selects" in p and "done when" not in p


def test_dialog_denies_without_a_mac_display():
    if sys.platform != "darwin":
        assert ask_dialog(ToolCall(id="1", name="x", arguments={}), "run rm -rf ~") == "no"
