"""A scripted ACP agent (stands in for `hermes acp`) for Freefall's Hermes-engine tests.

Speaks JSON-RPC 2.0 over stdio. Behaviour depends on the prompt text:
  "hello"      -> streams a two-chunk reply
  "click"      -> a tool call, a permission request, then reports which option the client chose
  "slow"       -> a tool call, then waits until session/cancel (answers stopReason=cancelled)
  "files"      -> asks the client to read a file (Freefall must refuse with -32601)
  "plan"       -> sends a plan update
  "fail"       -> a tool call that fails
  "two"        -> two permission requests at the same time
  "stubborn"   -> starts a child process, then ignores session/cancel (must be killed)
  "late"       -> ends the turn, then asks for permission afterwards
  "badid"      -> sends a response with an invalid id first, then replies normally
  "askme"      -> replies "QUESTION: Which file?" (a supervised step that needs the user)
  "refuseme"   -> ends the turn with stopReason=refusal
  "selfcancel" -> ends the turn with stopReason=cancelled without a session/cancel
  "whichmodel" -> replies with the model set by session/set_model (or "default")
  "fakeclaim"  -> only captures the screen, then claims "I clicked the Calculator icon."
session/set_model accepts any model except "no-such-model".
Env: FAKE_ACP_LOG = file for JSON lines about what happened; FAKE_ACP_SLOW_INIT = seconds to stall
initialize.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

lock = threading.Lock()
pending: dict[int, dict] = {}
answers: dict[int, threading.Event] = {}
cancelled = threading.Event()
models: dict[str, str] = {}
next_id = 1000


def send(msg: dict) -> None:
    with lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def update(sid: str, upd: dict) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": upd}})


def ask(method: str, params: dict) -> dict:
    global next_id
    with lock:
        next_id += 1
        rid = next_id
        answers[rid] = threading.Event()
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    answers[rid].wait(30)
    return pending.pop(rid, {})


def log(**kw) -> None:
    path = os.environ.get("FAKE_ACP_LOG")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps(kw) + "\n")


def perm(sid: str, tid: str) -> str:
    res = ask("session/request_permission", {
        "sessionId": sid, "toolCall": {"toolCallId": tid, "title": f"Do {tid}"},
        "options": [{"optionId": "ok1", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "no1", "name": "Reject", "kind": "reject_once"}]})
    outcome = (res.get("result") or {}).get("outcome") or {}
    return outcome.get("optionId") if outcome.get("outcome") == "selected" else "cancelled"


def chunk(sid: str, text: str) -> None:
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def prompt(rid: int, params: dict) -> None:
    sid = params["sessionId"]
    full = " ".join(b.get("text", "") for b in params.get("prompt", []))
    text = full.splitlines()[0] if full else ""  # keywords come from the first line (the step goal)
    log(prompt_session=sid)
    cancelled.clear()
    stop = "end_turn"
    if "click" in text:
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Click Send", "kind": "execute",
                     "status": "pending", "rawInput": {"action": "click", "element": 14}})
        res = ask("session/request_permission", {
            "sessionId": sid,
            "toolCall": {"toolCallId": "t1", "title": "Click Send", "rawInput": {"action": "click", "element": 14}},
            "options": [{"optionId": "ok1", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "okA", "name": "Always", "kind": "allow_always"},
                        {"optionId": "no1", "name": "Reject", "kind": "reject_once"}]})
        outcome = (res.get("result") or {}).get("outcome") or {}
        chosen = outcome.get("optionId") if outcome.get("outcome") == "selected" else "cancelled"
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1",
                     "status": "completed" if chosen in ("ok1", "okA") else "failed"})
        chunk(sid, f"permission={chosen}")
    elif "slow" in text:
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t2", "title": "Long task", "status": "in_progress"})
        cancelled.wait(30)
        stop = "cancelled"
    elif "two" in text:
        got = {}
        ts = [threading.Thread(target=lambda t=t: got.__setitem__(t, perm(sid, t))) for t in ("a", "b")]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        chunk(sid, f"a={got['a']} b={got['b']}")
    elif "stubborn" in text:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        log(child=child.pid)
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t9", "title": "Endless", "status": "in_progress"})
        time.sleep(300)
    elif "late" in text:
        def later():
            time.sleep(0.5)
            log(late=perm(sid, "late"))
        threading.Thread(target=later, daemon=True).start()
        chunk(sid, "done early")
    elif "badid" in text:
        send({"jsonrpc": "2.0", "id": [rid], "result": {"stopReason": "end_turn"}})
        chunk(sid, "still fine")
    elif "fakeclaim" in text:
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t4", "title": "computer_use", "kind": "other",
                     "status": "pending", "rawInput": {"action": "capture", "mode": "som"}})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t4", "status": "completed"})
        chunk(sid, "I clicked the Calculator icon.")
    elif "askme" in text:
        chunk(sid, "I looked.\nQUESTION: Which file?")
    elif "selfcancel" in text:
        stop = "cancelled"  # Hermes gives up on its own; nobody sent session/cancel
    elif "refuseme" in text:
        chunk(sid, "I won't do that.")
        stop = "refusal"
    elif "whichmodel" in text:
        chunk(sid, f"model={models.get(sid, 'default')}")
    elif "files" in text:
        res = ask("fs/read_text_file", {"sessionId": sid, "path": "/etc/hosts"})
        chunk(sid, f"fs_error={(res.get('error') or {}).get('code')}")
    elif "plan" in text:
        update(sid, {"sessionUpdate": "plan", "entries": [
            {"content": "Open Notes", "priority": "high", "status": "completed"},
            {"content": "Type hello", "priority": "high", "status": "pending"}]})
        chunk(sid, "planned")
    elif "fail" in text:
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t3", "title": "Open app", "status": "pending"})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t3", "status": "failed",
                     "content": [{"type": "content", "content": {"type": "text", "text": "no such app"}}]})
        chunk(sid, "could not open it")
    else:
        chunk(sid, "Hello ")
        chunk(sid, "from fake Hermes.")
    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": stop}})


def main() -> None:
    sessions = 0
    sys.stderr.write("fake hermes acp starting\n")
    print("not json: some agents log to stdout", flush=True)
    for line in sys.stdin:
        msg = json.loads(line)
        if "method" not in msg:  # a response to one of our requests
            pending[msg["id"]] = msg
            answers[msg["id"]].set()
            continue
        m, p, rid = msg["method"], msg.get("params") or {}, msg.get("id")
        if m == "initialize":
            time.sleep(float(os.environ.get("FAKE_ACP_SLOW_INIT", "0")))
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                "agentInfo": {"name": "fake-hermes", "version": "0.0.1"}, "authMethods": []}})
        elif m == "session/new":
            sessions += 1
            log(new_session=f"s{sessions}")
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": f"s{sessions}"}})
        elif m == "session/prompt":
            threading.Thread(target=prompt, args=(rid, p), daemon=True).start()
        elif m == "session/set_model":
            log(set_model=p.get("modelId"), session=p.get("sessionId"))
            if p.get("modelId") == "no-such-model":
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown model"}})
            else:
                models[p["sessionId"]] = p["modelId"]
                send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif m == "session/cancel":
            cancelled.set()
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"no {m}"}})


if __name__ == "__main__":
    main()
