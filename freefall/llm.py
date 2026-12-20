"""Thin wrapper over any OpenAI-compatible chat-completions endpoint.

Works with Ollama, LM Studio, llama.cpp, vLLM, OpenRouter, etc. Supports
native tool calling and a prompt-only fallback (JSON in the reply) for
models or servers without tool support. Also rescues tool calls that local
models leak into the text (e.g. Qwen's <tool_call> tags).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from .config import Config


class LLMError(RuntimeError):
    pass


class ToolModeChanged(Exception):
    """Raised once when the server rejects native tools and we fall back."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Reply:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    native: bool = False  # tool calls came through the API's tool_calls field
    message: dict[str, Any] = field(default_factory=dict)  # to append to history


_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_TOOL_TAG_RE = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json|tool_call|tool)?\s*\n?(.*?)```", re.S | re.I)


def _loads(s: str) -> Any:
    s = s.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        # tolerate single quotes / trailing commas from small models
        fixed = re.sub(r",\s*([}\]])", r"\1", s)
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            return None


def _normalise_call(obj: Any, known: set[str]) -> ToolCall | None:
    if not isinstance(obj, dict):
        return None
    if "function" in obj and isinstance(obj["function"], dict):  # OpenAI-shaped
        obj = obj["function"]
    name = obj.get("name") or obj.get("tool") or obj.get("action") or obj.get("function")
    if not isinstance(name, str) or name not in known:
        return None
    args = None
    for key in ("arguments", "args", "parameters", "input", "params"):
        if key in obj:
            args = obj[key]
            break
    if isinstance(args, str):
        args = _loads(args) or {}
    if args is None:  # flat form: {"action": "click", "x": 1, "y": 2}
        args = {k: v for k, v in obj.items() if k not in ("name", "tool", "action", "function", "type")}
    if not isinstance(args, dict):
        args = {}
    return ToolCall(id="call_" + uuid.uuid4().hex[:12], name=name, arguments=args)


def _collect(obj: Any, known: set[str]) -> list[ToolCall]:
    items = obj if isinstance(obj, list) else [obj]
    if isinstance(obj, dict) and isinstance(obj.get("tool_calls") or obj.get("actions"), list):
        items = obj.get("tool_calls") or obj.get("actions")
    calls = [c for c in (_normalise_call(i, known) for i in items) if c]
    return calls


def strip_thinking(text: str) -> str:
    text = _THINK_RE.sub("", text or "")
    # some servers drop the opening <think> tag
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.strip()


def extract_tool_calls(text: str, known: set[str]) -> tuple[str, list[ToolCall]]:
    """Find tool calls written as text. Returns (remaining_text, calls)."""
    text = strip_thinking(text)
    calls: list[ToolCall] = []
    remaining = text

    for regex in (_TOOL_TAG_RE, _FENCE_RE):
        found = False
        for m in regex.finditer(text):
            parsed = _loads(m.group(1))
            got = _collect(parsed, known) if parsed is not None else []
            if got:
                calls.extend(got)
                remaining = remaining.replace(m.group(0), "")
                found = True
        if found:
            return remaining.strip(), calls

    # bare JSON anywhere in the text
    decoder = json.JSONDecoder()
    i = 0
    while i < len(text):
        if text[i] in "[{":
            try:
                obj, end = decoder.raw_decode(text, i)
            except json.JSONDecodeError:
                i += 1
                continue
            got = _collect(obj, known)
            if got:
                calls.extend(got)
                remaining = (text[:i] + text[end:]).strip()
                return remaining, calls
            i = end
        else:
            i += 1
    return text, []


class LLM:
    def __init__(self, cfg: Config):
        from openai import OpenAI

        self.cfg = cfg
        self.model = cfg.model_name()
        self.base_url = cfg.base_url()
        headers = {}
        if cfg.is_openrouter():
            headers["X-Title"] = "Freefall"
        self.client = OpenAI(
            base_url=self.base_url,
            api_key=cfg.api_key(),
            timeout=float(cfg.model.get("timeout", 120)),
            max_retries=1,
            default_headers=headers or None,
        )
        mode = (cfg.model.get("tool_mode") or "auto").lower()
        self._auto = mode == "auto"
        self.tool_mode = "prompt" if mode == "prompt" else "native"

    def complete(self, messages: list[dict], tools: list[dict]) -> Reply:
        from openai import APIConnectionError, APIStatusError, APITimeoutError

        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": float(self.cfg.model.get("temperature", 0.0)),
            "max_tokens": int(self.cfg.model.get("max_tokens", 1024)),
        }
        extra = self.cfg.model.get("extra_body") or {}
        if extra:
            kwargs["extra_body"] = extra
        if self.tool_mode == "native" and tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        try:
            resp = self.client.chat.completions.create(**kwargs)
        except APIConnectionError as e:
            raise LLMError(
                f"Can't reach {self.base_url}. Is the server running? ({e.__class__.__name__})"
            ) from e
        except APITimeoutError as e:
            raise LLMError(f"The model at {self.base_url} timed out.") from e
        except APIStatusError as e:
            body = _error_text(e)
            if self._auto and self.tool_mode == "native" and "tool" in body.lower():
                self.tool_mode = "prompt"
                self._auto = False
                raise ToolModeChanged(body) from e
            raise LLMError(f"{e.status_code} from {self.base_url}: {body}") from e

        if not resp.choices:
            raise LLMError(f"Empty response from model: {resp}")
        msg = resp.choices[0].message
        known = {t["function"]["name"] for t in tools}
        text = strip_thinking(msg.content or "")

        if msg.tool_calls:
            calls = []
            for tc in msg.tool_calls:
                args = tc.function.arguments
                parsed = _loads(args) if isinstance(args, str) else args
                calls.append(ToolCall(id=tc.id or "call_" + uuid.uuid4().hex[:12],
                                      name=tc.function.name, arguments=parsed or {}))
            message = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                    }
                    for c in calls
                ],
            }
            if text:  # omit empty content: some servers reject null, others empty strings
                message["content"] = text
            return Reply(text=text, tool_calls=calls, native=True, message=message)

        remaining, calls = extract_tool_calls(text, known)
        return Reply(
            text=remaining,
            tool_calls=calls,
            native=False,
            message={"role": "assistant", "content": text or "(no reply)"},
        )

    def list_models(self) -> list[str]:
        try:
            return [m.id for m in self.client.models.list().data]
        except Exception:
            return []


def _error_text(e: Exception) -> str:
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict):
            return str(err.get("message") or err)
        return str(err)
    return str(getattr(e, "message", "") or e)


def history_to_prompt_mode(messages: list[dict]) -> list[dict]:
    """Rewrite native tool-call history into plain user/assistant turns."""
    out: list[dict] = []
    pending: list[str] = []
    names: dict[str, str] = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            names[tc["id"]] = tc["function"]["name"]
        if m.get("role") == "tool":
            pending.append(f"{names.get(m.get('tool_call_id', ''), 'tool')}: {m.get('content')}")
            continue
        if pending:
            out.append({"role": "user", "content": "Tool results:\n" + "\n".join(pending)})
            pending = []
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = [
                {"name": tc["function"]["name"], "arguments": _loads(tc["function"]["arguments"]) or {}}
                for tc in m["tool_calls"]
            ]
            text = (m.get("content") or "").strip()
            out.append({"role": "assistant",
                        "content": (text + "\n" if text else "") + "```json\n" + json.dumps(calls) + "\n```"})
        else:
            out.append(m)
    if pending:
        out.append({"role": "user", "content": "Tool results:\n" + "\n".join(pending)})
    return out
