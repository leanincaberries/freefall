"""Guide mode as a Hermes plugin: the plugin's tools, the socket protocol and the overlay helper's checks."""

from __future__ import annotations

import json
import math
import os
import re
import socket
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "hermes_plugins" / "freefall_guide"
sys.path.insert(0, str(PLUGIN_DIR.parent))

import freefall_guide  # noqa: E402  (the plugin, imported the way Hermes loads a package)
from freefall_guide import tools as plugin_tools  # noqa: E402

from freefall.guide.app import GuideController  # noqa: E402
from freefall.guide.protocol import MAX_LABEL, MAX_MARKS, OPS, GuideError, clean_label, parse  # noqa: E402
from freefall.guide.server import GuideServer  # noqa: E402


class FakeCtx:
    def __init__(self):
        self.tools: list[dict] = []

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)


@pytest.fixture
def sock_path(tmp_path, monkeypatch):
    path = tmp_path / "run" / "guide.sock"
    monkeypatch.setenv("FREEFALL_GUIDE_SOCKET", str(path))
    return path


@pytest.fixture
def helper(sock_path):
    drawn: list[tuple[str, object]] = []
    controller = GuideController(lambda op, a: drawn.append((op, a)))
    server = GuideServer(controller.handle, sock_path)
    server.start()
    yield drawn
    server.stop()


def call(handler, args=None) -> dict:
    out = handler(args or {}, task_id="t1", session_id="s1")
    assert isinstance(out, str)
    return json.loads(out)


# -- plugin registration ------------------------------------------------------------------

def test_register_adds_four_draw_only_tools():
    ctx = FakeCtx()
    freefall_guide.register(ctx)
    names = [t["name"] for t in ctx.tools]
    assert names == ["guide_point_at", "guide_highlight_box", "guide_clear", "guide_status"]
    for t in ctx.tools:
        assert t["toolset"] == "freefall_guide"
        assert t["schema"]["name"] == t["name"]
        assert t["schema"]["parameters"]["type"] == "object"
        assert callable(t["handler"])


def test_manifest_lists_the_registered_tools():
    text = (PLUGIN_DIR / "plugin.yaml").read_text()
    assert re.search(r"^name: freefall-guide$", text, re.M)
    listed = re.findall(r"^  - (guide_\w+)$", text, re.M)
    assert listed == [s["name"] for s, _ in freefall_guide.TOOLS]


def test_plugin_is_standard_library_only():
    """Hermes runs the plugin in its own Python, where Freefall and Qt are not installed."""
    import ast

    for f in PLUGIN_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = [(node.module or "").split(".")[0]]
            else:
                continue
            for root in roots:
                assert root in sys.stdlib_module_names or root == "__future__", f"{f.name} imports {root}"


def test_no_operation_can_click_or_type():
    assert set(OPS) == {"point", "box", "clear", "status"}
    for verb in ("click", "type", "move", "key", "press", "drag", "scroll"):
        with pytest.raises(GuideError):
            parse({"v": 1, "op": verb, "x": 0.5, "y": 0.5})


# -- without the helper -----------------------------------------------------------------------

def test_tools_report_missing_overlay_instead_of_raising(sock_path):
    for _, handler in freefall_guide.TOOLS:
        reply = call(handler, {"x": 0.5, "y": 0.5})
        assert reply["ok"] is False
        assert "freefall guide" in reply["error"]


def test_dead_socket_is_reported(sock_path):
    sock_path.parent.mkdir(parents=True)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sock_path))
    s.close()  # file left behind, nobody listening
    reply = call(plugin_tools.status)
    assert reply["ok"] is False and "Could not reach" in reply["error"]


def test_handler_survives_bad_args(helper):
    for bad in (None, "x=0.5", [0.5, 0.5], 7):
        assert json.loads(plugin_tools.point_at(bad))["ok"] is False
        assert json.loads(plugin_tools.highlight_box(bad))["ok"] is False
    assert helper == []


def test_existing_shared_folder_is_refused_not_chmodded(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    with pytest.raises(RuntimeError, match="writable by other users"):
        GuideServer(lambda m: {"ok": True}, shared / "guide.sock").start()
    assert stat.S_IMODE(shared.stat().st_mode) == 0o777


def test_existing_private_folder_keeps_its_mode(tmp_path):
    own = tmp_path / "own"
    own.mkdir(mode=0o755)
    os.chmod(own, 0o755)
    server = GuideServer(lambda m: {"ok": True}, own / "guide.sock")
    server.start()
    server.stop()
    assert stat.S_IMODE(own.stat().st_mode) == 0o755


def test_draw_runs_on_the_qt_main_thread(tmp_path):
    """Server threads must never touch the overlay widget directly."""
    import threading

    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication, QObject, Signal, Slot

    app = QCoreApplication.instance() or QCoreApplication([])
    seen = []

    class Bridge(QObject):
        drawn = Signal(str, object)

        @Slot(str, object)
        def on_draw(self, op, a):
            seen.append(threading.current_thread() is threading.main_thread())

    bridge = Bridge()
    bridge.drawn.connect(bridge.on_draw)
    t = threading.Thread(target=lambda: bridge.drawn.emit("clear", None))
    t.start()
    t.join()
    app.processEvents()
    assert seen == [True]


# -- end to end through the socket ---------------------------------------------------------

def test_point_box_clear_status_round_trip(helper):
    r = call(plugin_tools.point_at, {"x": 0.25, "y": 0.75, "label": "Click Save"})
    assert r["ok"] is True
    assert helper[-1] == ("mark", {"shape": "point", "fx": 0.25, "fy": 0.75, "label": "Click Save"})

    r = call(plugin_tools.highlight_box, {"x1": 0.1, "y1": 0.2, "x2": 0.3, "y2": 0.4, "label": "Menu"})
    assert r["ok"] is True and len(r["marks"]) == 2
    assert helper[-1] == ("mark", {"shape": "box", "fx1": 0.1, "fy1": 0.2, "fx2": 0.3, "fy2": 0.4, "label": "Menu"})

    assert len(call(plugin_tools.status)["marks"]) == 2
    assert call(plugin_tools.clear)["marks"] == []
    assert helper[-1] == ("clear", None)
    assert call(plugin_tools.status) == {"ok": True, "marks": []}


def test_invalid_requests_are_refused_and_not_drawn(helper):
    bad = [
        (plugin_tools.point_at, {"x": 1.5, "y": 0.5}),
        (plugin_tools.point_at, {"x": -0.1, "y": 0.5}),
        (plugin_tools.point_at, {"x": "0.5", "y": 0.5}),
        (plugin_tools.point_at, {"x": True, "y": 0.5}),
        (plugin_tools.point_at, {"y": 0.5}),
        (plugin_tools.highlight_box, {"x1": 0.5, "y1": 0.5, "x2": 0.4, "y2": 0.6}),
        (plugin_tools.point_at, {"x": 0.5, "y": 0.5, "label": 7}),
    ]
    for handler, args in bad:
        r = call(handler, args)
        assert r["ok"] is False, args
    assert helper == []


def test_nan_and_infinity_are_refused():
    for value in (math.nan, math.inf):
        with pytest.raises(GuideError):
            parse({"v": 1, "op": "point", "x": value, "y": 0.5})


def test_protocol_version_is_checked():
    with pytest.raises(GuideError, match="version"):
        parse({"v": 2, "op": "status"})
    with pytest.raises(GuideError):
        parse(["not", "an", "object"])


def test_labels_are_cleaned_and_capped():
    assert clean_label("Click\x1b[31m Save\n\tnow") == "Click [31m Save now"
    long = clean_label("x" * 500)
    assert len(long) == MAX_LABEL and long.endswith("…")
    assert clean_label(None) == ""


def test_marks_are_capped(helper):
    for i in range(MAX_MARKS + 5):
        r = call(plugin_tools.point_at, {"x": 0.5, "y": i / 100})
    assert len(r["marks"]) == MAX_MARKS
    assert r["marks"][-1]["y"] == pytest.approx((MAX_MARKS + 4) / 100)


def test_non_json_and_oversize_requests(helper, sock_path):
    def raw(data: bytes) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(3)
            s.connect(str(sock_path))
            s.sendall(data)
            s.shutdown(socket.SHUT_WR)
            return json.loads(s.makefile().readline())

    assert raw(b"hello\n") == {"ok": False, "error": "request is not JSON"}
    assert raw(b"x" * (70 * 1024)) == {"ok": False, "error": "request too large"}
    assert helper == []


# -- socket safety --------------------------------------------------------------------------

def test_socket_is_private_to_the_user(helper, sock_path):
    assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(sock_path.parent.stat().st_mode) == 0o700


def test_stale_socket_is_replaced(sock_path):
    sock_path.parent.mkdir(parents=True)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sock_path))
    s.close()
    server = GuideServer(lambda m: {"ok": True}, sock_path)
    server.start()
    try:
        assert call(plugin_tools.status) == {"ok": True}
    finally:
        server.stop()
    assert not sock_path.exists()


def test_refuses_to_replace_a_regular_file(sock_path):
    sock_path.parent.mkdir(parents=True)
    sock_path.write_text("not a socket")
    with pytest.raises(RuntimeError, match="not a socket"):
        GuideServer(lambda m: {"ok": True}, sock_path).start()
    assert sock_path.read_text() == "not a socket"


def test_refuses_to_start_twice(helper, sock_path):
    with pytest.raises(RuntimeError, match="already listening"):
        GuideServer(lambda m: {"ok": True}, sock_path).start()
    assert call(plugin_tools.status)["ok"] is True  # the first one keeps working


def test_cli_has_guide_command(monkeypatch):
    from freefall import cli

    seen = {}
    monkeypatch.setattr("freefall.guide.app.run_guide_overlay", lambda path: seen.setdefault("path", path) and 0)
    cli.main(["guide", "--socket", "/tmp/x.sock"])
    assert seen["path"] == "/tmp/x.sock"
