import json
import sys

import pytest
from PIL import Image

from freefall.actions import get_xy, normalise_keys
from freefall.config import Config, apply_overrides
from freefall.llm import extract_tool_calls, history_to_prompt_mode, strip_thinking
from freefall.screen import Frame, resolve_coordinate_space

KNOWN = {"click", "type_text", "press_keys", "finish", "point_at"}


def frame(space, img=(1280, 800), mon=(0, 0, 2560, 1600)):
    return Frame(image=Image.new("RGB", img), left=mon[0], top=mon[1], width=mon[2], height=mon[3], space=space)


# -- coordinates -------------------------------------------------------------------------------------
def test_pixels_map_through_hidpi_scale():
    f = frame("pixels")  # retina-ish: bitmap 2x the monitor's logical size is handled via fractions
    assert f.to_screen(640, 400) == (1280, 800)


def test_norm1000_and_norm1():
    assert frame("norm1000").to_screen(500, 500) == (1280, 800)
    assert frame("norm1").to_screen(0.25, 0.75) == (640, 1200)


def test_offset_monitor_and_clamping():
    f = frame("norm1000", mon=(-1920, 0, 1920, 1080))
    assert f.to_screen(0, 0) == (-1919, 1)  # never the exact corner (pyautogui fail-safe)
    assert f.to_screen(5000, -50) == (-1920 + 1918, 1)


def test_screen_to_model_roundtrip():
    f = frame("pixels")
    x, y = f.screen_to_model(*f.to_screen(321, 123))
    assert abs(x - 321) <= 1 and abs(y - 123) <= 1


@pytest.mark.parametrize("name,expected", [
    ("qwen3-vl:8b", "norm1000"),
    ("qwen/qwen3-vl-235b-a22b-instruct", "norm1000"),
    ("z-ai/glm-4.5v", "norm1000"),
    ("google/gemini-2.5-flash", "norm1000"),
    ("qwen2.5vl:7b", "pixels"),
    ("anthropic/claude-sonnet-4.5", "pixels"),
])
def test_auto_coordinate_space(name, expected):
    assert resolve_coordinate_space("auto", name) == expected
    assert resolve_coordinate_space("norm1", name) == "norm1"


def test_get_xy_variants():
    assert get_xy({"x": "10", "y": 20}) == (10.0, 20.0)
    assert get_xy({"coordinate": [5, 6]}) == (5.0, 6.0)
    assert get_xy({"point": "(7, 8)"}) == (7.0, 8.0)
    assert get_xy({"start_box": [0, 0, 10, 20]}) == (5.0, 10.0)
    assert get_xy({"point_2d": [746, 728]}) == (746.0, 728.0)  # Qwen-VL grounding format
    assert get_xy({"bbox_2d": [700, 700, 800, 760]}) == (750.0, 730.0)
    assert get_xy({"coordinate": [[3, 4]]}) == (3.0, 4.0)
    assert get_xy({"position": {"x": 1, "y": 2}}) == (1.0, 2.0)
    assert get_xy({"point": "[5, 6]"}) == (5.0, 6.0)
    with pytest.raises(ValueError, match="got {'label': 'Settings'}"):
        get_xy({"label": "Settings"})
    with pytest.raises(ValueError):
        get_xy({})


# -- keys ----------------------------------------------------------------------------------------------
def test_normalise_keys():
    assert normalise_keys("Enter") == ["enter"]
    assert normalise_keys("ctrl+shift+T") == ["ctrl", "shift", "t"]
    assert normalise_keys(["Control", "Return"]) == ["ctrl", "enter"]
    assert normalise_keys("ctrl++") == ["ctrl", "+"]
    mod = "command" if sys.platform == "darwin" else "ctrl"
    assert normalise_keys("cmd+c") == [mod, "c"]


# -- parsing model output -------------------------------------------------------------------------------
def test_extract_qwen_tool_call_tags():
    text = 'Sure.\n<tool_call>\n{"name": "click", "arguments": {"x": 1, "y": 2}}\n</tool_call>'
    rest, calls = extract_tool_calls(text, KNOWN)
    assert rest == "Sure."
    assert [(c.name, c.arguments) for c in calls] == [("click", {"x": 1, "y": 2})]


def test_extract_fenced_list_and_string_args():
    text = 'Opening it.\n```json\n[{"name":"click","arguments":"{\\"x\\": 3, \\"y\\": 4}"},' \
           '{"name":"type_text","arguments":{"text":"hi"}}]\n```'
    rest, calls = extract_tool_calls(text, KNOWN)
    assert rest == "Opening it."
    assert [c.name for c in calls] == ["click", "type_text"]
    assert calls[0].arguments == {"x": 3, "y": 4}


def test_extract_flat_action_and_bare_json():
    rest, calls = extract_tool_calls('I will click. {"action": "click", "x": 9, "y": 8}', KNOWN)
    assert calls[0].name == "click" and calls[0].arguments == {"x": 9, "y": 8}
    assert rest == "I will click."


def test_plain_text_and_unknown_tools_are_not_calls():
    rest, calls = extract_tool_calls('The total is {"a": 1}. Done.', KNOWN)
    assert calls == [] and "total" in rest
    rest, calls = extract_tool_calls('{"name": "rm_rf", "arguments": {}}', KNOWN)
    assert calls == []


def test_strip_thinking():
    assert strip_thinking("<think>hmm</think>Answer") == "Answer"
    assert strip_thinking("hmm</think> Answer") == "Answer"


def test_history_to_prompt_mode():
    hist = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "click", "arguments": '{"x": 1, "y": 2}'}}]},
        {"role": "tool", "tool_call_id": "a", "content": "clicked"},
        {"role": "user", "content": "next"},
    ]
    out = history_to_prompt_mode(hist)
    assert [m["role"] for m in out] == ["user", "assistant", "user", "user"]
    assert "click" in out[1]["content"] and json.loads(out[1]["content"].split("```json\n")[1].split("\n```")[0])
    assert out[2]["content"] == "Tool results:\nclick: clicked"


# -- config ---------------------------------------------------------------------------------------------------
def test_provider_switch_resets_model(monkeypatch):
    monkeypatch.delenv("FREEFALL_MODEL", raising=False)
    monkeypatch.delenv("FREEFALL_BASE_URL", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    cfg = Config()
    cfg.model["model"] = "qwen3-vl:8b"
    apply_overrides(cfg, provider="openrouter")
    assert cfg.base_url() == "https://openrouter.ai/api/v1"
    assert cfg.model_name().startswith("qwen/")
    assert cfg.api_key() == "sk-or-test"
    assert cfg.is_openrouter()
