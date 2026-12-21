"""The offline click-accuracy test scores clicks and element numbers without touching the screen."""

from __future__ import annotations

import json

from PIL import Image

from freefall.grounding import load_cases, main, mark_clicks, numbered_image, run, summary
from freefall.llm import Reply

from test_orchestrator import call


class ScriptedLLM:
    """Answers pixel prompts with a click and numbered prompts with text, in order."""

    model, base_url, tool_mode = "qwen/qwen3-vl-30b-a3b-instruct", "http://fake", "native"

    def __init__(self, clicks, numbers, points=()):
        self.clicks, self.numbers, self.points = list(clicks), list(numbers), list(points)
        self.asked: list[tuple[list, list]] = []

    def complete(self, messages, tools):
        self.asked.append((messages, tools))
        if tools:
            args = self.clicks.pop(0)
            return Reply(text="", tool_calls=[call("click", **args)] if args is not None else [], native=True)
        if "Localize" in json.dumps(messages):
            return Reply(text=self.points.pop(0), native=True)
        return Reply(text=self.numbers.pop(0), native=True)


def make_case(root):
    """A 1440x900 'screen' sent at 1280x800 (as on the user's Mac), two buttons."""
    case = root / "calculator"
    case.mkdir(parents=True)
    Image.new("RGB", (1280, 800), (200, 200, 200)).save(case / "screen.png")
    (case / "targets.json").write_text(json.dumps({
        "monitor": {"left": 0, "top": 0, "width": 1440, "height": 900},
        "elements": [
            {"label": "7", "role": "AXButton", "frame": [720, 450, 40, 30]},  # centre (740, 465)
            {"label": "4", "role": "AXButton", "frame": [720, 490, 40, 30]},
        ],
        "targets": [{"instruction": "Click the 7 button", "element": 0}],
    }))
    return root


def test_pixel_clicks_are_mapped_like_the_local_loop_and_scored(tmp_path):
    cases = load_cases(make_case(tmp_path))
    # qwen3-vl answers in 0..1000: (514, 517) -> (740, 465) on a 1440x900 screen = inside "7";
    # (514, 561) -> (740, 505) = inside "4", the row below (what the user saw on the Mac).
    llm = ScriptedLLM(clicks=[{"x": 514, "y": 517}, {"x": 514, "y": 561}, {"foo": 1}],
                      numbers=["0", "[1]", "I would click 0"])
    results = run(llm, cases, repeats=3, modes=("pixels", "numbered"), log=lambda *_: None)
    pixels = [r for r in results if r.mode == "pixels"]
    assert [r.hit for r in pixels] == [True, False, False]
    assert pixels[0].screen_point == (740, 465)
    assert pixels[1].miss_distance == 40.0
    assert "missing coordinates" in pixels[2].answer
    numbered = [r for r in results if r.mode == "numbered"]
    assert [r.chosen for r in numbered] == [0, 1, 0]
    assert [r.hit for r in numbered] == [True, False, True]
    text = summary(results, llm.model)
    assert "pixels    1/3 hit" in text and "numbered  2/3 hit" in text


def test_no_click_is_a_miss_and_prompts_carry_the_screenshot(tmp_path):
    cases = load_cases(make_case(tmp_path))
    llm = ScriptedLLM(clicks=[None], numbers=["0"])
    results = run(llm, cases, repeats=1, modes=("pixels", "numbered"), log=lambda *_: None)
    assert not results[0].hit and "no tool call" in results[0].answer
    pixel_msgs, tools = llm.asked[0]
    assert tools and pixel_msgs[0]["role"] == "system" and "Click the 7 button" in json.dumps(pixel_msgs[1])
    numbered_msgs, no_tools = llm.asked[1]
    assert no_tools == [] and "[0] AXButton '7'" in numbered_msgs[0]["content"][0]["text"]


def test_pictures_are_drawn(tmp_path):
    cases = load_cases(make_case(tmp_path))
    llm = ScriptedLLM(clicks=[{"x": 514, "y": 517}], numbers=["0"])
    results = run(llm, cases, repeats=1, modes=("pixels", "numbered"), log=lambda *_: None)
    assert numbered_image(cases[0]).size == (1280, 800)
    marked = mark_clicks(cases[0], results)
    assert marked.getpixel((round(740 * 1280 / 1440), round(465 * 800 / 900))) == (0, 200, 0)  # a green hit dot


def test_bad_target_index_is_refused(tmp_path):
    root = make_case(tmp_path)
    meta = json.loads((root / "calculator" / "targets.json").read_text())
    meta["targets"][0]["element"] = 5
    (root / "calculator" / "targets.json").write_text(json.dumps(meta))
    try:
        load_cases(root)
    except ValueError as e:
        assert "names element 5" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_empty_folder_reports_no_cases(tmp_path, capsys):
    assert main([str(tmp_path)]) == 2
    assert "No cases" in capsys.readouterr().err


def test_preview_writes_numbered_pictures(tmp_path, capsys):
    root = make_case(tmp_path)
    assert main(["preview", str(root)]) == 0
    assert (root / "calculator" / "numbered.png").exists()
    assert "Click the 7 button -> [0] '7'" in capsys.readouterr().out


def test_localize_mode_asks_natively_and_maps_0_to_1000(tmp_path):
    cases = load_cases(make_case(tmp_path))
    llm = ScriptedLLM(clicks=[], numbers=[], points=['{"x": 514, "y": 517}', "(514, 561)", "I can't see it"])
    results = run(llm, cases, repeats=3, modes=("localize",), log=lambda *_: None)
    assert [r.hit for r in results] == [True, False, False]
    assert results[0].screen_point == (740, 465) and results[1].miss_distance == 40.0
    prompt = json.dumps(llm.asked[0][0])
    assert "Your target is: the 7 button" in prompt and llm.asked[0][1] == []


def test_holo_and_fara_answer_in_0_to_1000():
    from freefall.screen import resolve_coordinate_space

    for name in ("holo3-1-35b-a3b", "Hcompany/Holo-3.1-35B-A3B", "holo4-27b", "microsoft/Fara1.5-27B"):
        assert resolve_coordinate_space("auto", name) == "norm1000", name
