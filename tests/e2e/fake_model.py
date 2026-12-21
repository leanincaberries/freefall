"""A fake OpenAI-compatible vision model for end-to-end tests.

It decodes the screenshot it receives, finds the pure-green text field and
pure-red button of tests/e2e/target_app.py by colour, and answers with tool
calls in the requested coordinate space. With --no-tools it rejects the
`tools` parameter (like a model without tool support) and answers in JSON
text instead, exercising Freefall's prompt-mode fallback.

    python fake_model.py --port 8765 --space norm1000 --log requests.jsonl
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image


def centroid(img: Image.Image, want: tuple[int, int, int], tol: int = 60):
    small = img.convert("RGB")
    xs = ys = n = 0
    px = small.load()
    for y in range(0, small.height, 2):
        for x in range(0, small.width, 2):
            r, g, b = px[x, y]
            if abs(r - want[0]) < tol and abs(g - want[1]) < tol and abs(b - want[2]) < tol:
                xs += x
                ys += y
                n += 1
    if n < 5:
        return None
    return xs / n, ys / n


def last_image(messages) -> Image.Image | None:
    for m in reversed(messages):
        content = m.get("content")
        if isinstance(content, list):
            for part in reversed(content):
                if part.get("type") == "image_url":
                    data = part["image_url"]["url"].split(",", 1)[1]
                    return Image.open(io.BytesIO(base64.b64decode(data)))
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "fake-model/0.1"

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list", "data": [{"id": "fake-vl", "object": "model"}]})
        else:
            self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        opts = self.server.opts
        with open(opts.log, "a") as f:
            f.write(json.dumps({
                "has_tools": "tools" in req,
                "roles": [m["role"] for m in req["messages"]],
                "system": req["messages"][0]["content"][:4000],
                "images": sum(1 for m in req["messages"] if isinstance(m.get("content"), list)
                              for p in m["content"] if p.get("type") == "image_url"),
            }) + "\n")
        if opts.no_tools and "tools" in req:
            self._send(400, {"error": {"message": "fake-vl does not support tools"}})
            return

        if opts.delay:
            import time

            time.sleep(opts.delay)
        names = [t["function"]["name"] for t in req.get("tools", [])]
        if not names:  # prompt mode: tools are listed in the system prompt
            names = re.findall(r"^- (\w+)\(", req["messages"][0]["content"], re.M)
        calls, text = self.decide(req["messages"], names)
        if "tools" in req:
            msg = {"role": "assistant", "content": text, "tool_calls": [
                {"id": f"call_{i}", "type": "function",
                 "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(calls)]}
            if not calls:
                del msg["tool_calls"]
        else:
            content = text or ""
            if calls:
                content += "\n```json\n" + json.dumps([{"name": n, "arguments": a} for n, a in calls]) + "\n```"
            msg = {"role": "assistant", "content": content}
        self._send(200, {
            "id": "chatcmpl-fake", "object": "chat.completion", "model": "fake-vl", "created": 0,
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    def to_space(self, img: Image.Image, pt):
        x, y = pt
        if self.server.opts.space == "norm1000":
            return round(x / img.width * 1000), round(y / img.height * 1000)
        return round(x), round(y)

    @staticmethod
    def has_text_in_green(img) -> bool:
        """Dark (text) pixels inside the green field's bounding box."""
        px = img.convert("RGB").load()
        greens = [(x, y) for y in range(0, img.height, 2) for x in range(0, img.width, 2)
                  if px[x, y][1] > 200 and px[x, y][0] < 80 and px[x, y][2] < 80]
        if not greens:
            return False
        x1, x2 = min(p[0] for p in greens), max(p[0] for p in greens)
        y1, y2 = min(p[1] for p in greens), max(p[1] for p in greens)
        dark = sum(1 for y in range(y1, y2) for x in range(x1, x2) if sum(px[x, y]) < 200)
        return dark > 10

    def decide(self, messages, tool_names=()):
        """Tiny scripted 'policy' driven by what it sees in the screenshot.

        do mode:    step 1 click the green field and type, step 2 click the red button, then finish
        guide mode: point at the red button and wait for the user, then finish
        """
        img = last_image(messages)

        def text_of(m):
            c = m.get("content")
            return c[0].get("text", "") if isinstance(c, list) and c else (c or "")

        system = text_of(messages[0]) if messages and messages[0]["role"] == "system" else ""
        if "coordinator of Freefall" in system:  # coordinator mode: the planner
            if "make_plan" in tool_names:
                return [("make_plan", {"steps": [
                    {"goal": "Type hello freefall into the green field",
                     "success": "the green field contains text"},
                    {"goal": "Press the red button", "success": "the red button has been pressed"},
                ]})], ""
            return [("finish", {"message": "All done."})], ""
        if "You are the verifier" in system:
            step_text = text_of(messages[-1])
            passed, reason = True, "looks done"
            if "green field" in step_text:
                passed = self.has_text_in_green(img)
                reason = "the field has text" if passed else "the field is empty"
            return [("verdict", {"passed": passed, "reason": reason})], ""

        # the current request = last user message that isn't an automatic screenshot/results turn
        start = max(i for i, m in enumerate(messages) if m["role"] == "user"
                    and not text_of(m).startswith(("Here is the screen", "Results:", "Tool results:")))
        steps_done = sum(1 for m in messages[start:] if m["role"] == "assistant")
        request = text_of(messages[start])
        if request.startswith("Do this one step"):  # coordinator mode: a screen worker step
            if steps_done > 0:
                return [("finish", {"message": "Done with this step."})], ""
            if "green field" in request.split("\n", 1)[0]:
                green = centroid(img, (0, 255, 0))
                if not green:
                    return [], "I can't find the green field."
                x, y = self.to_space(img, green)
                return [("click", {"x": x, "y": y}), ("type_text", {"text": "hello freefall"})], ""
            red = centroid(img, (255, 0, 0))
            if not red:
                return [], "I can't find the red button."
            x, y = self.to_space(img, red)
            return [("click", {"x": x, "y": y})], ""
        if "Settings button" in request:  # `freefall doctor` calibration
            blue = centroid(img, (60, 110, 240), tol=30)
            x, y = self.to_space(img, blue)
            return [("click", {"x": x, "y": y})], ""
        guide = bool(tool_names) and "click" not in tool_names
        if guide:
            red = centroid(img, (255, 0, 0))
            if steps_done == 0 and red:
                x, y = self.to_space(img, red)
                return [("point_at", {"x": x, "y": y, "label": "Press this red button"}),
                        ("wait_for_user", {"timeout": 5})], "Press the red button."
            return [("finish", {"message": "Nice, that's it."})], ""
        if steps_done == 0:
            green = centroid(img, (0, 255, 0))
            if not green:
                return [], "I can't find the green field."
            x, y = self.to_space(img, green)
            return [("click", {"x": x, "y": y}),
                    ("type_text", {"text": "hello freefall"})], "Typing into the field."
        if steps_done == 1:
            red = centroid(img, (255, 0, 0))
            if not red:
                return [], "I can't find the red button."
            x, y = self.to_space(img, red)
            return [("click", {"x": x, "y": y})], ""
        return [("finish", {"message": "Typed it and pressed the button."})], ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--space", choices=["pixels", "norm1000"], default="norm1000")
    ap.add_argument("--no-tools", action="store_true")
    ap.add_argument("--log", default="requests.jsonl")
    ap.add_argument("--delay", type=float, default=0.0, help="seconds to 'think' per request")
    opts = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", opts.port), Handler)
    srv.opts = opts
    print(f"fake model on :{opts.port} space={opts.space} no_tools={opts.no_tools}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
