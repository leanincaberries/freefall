"""Tool handlers. Each returns a JSON string and never raises, as Hermes plugin handlers must."""

from __future__ import annotations

import json

from . import client


def _reply(result: dict) -> str:
    return json.dumps(result)


def _args(args: object) -> dict:
    return args if isinstance(args, dict) else {}


def _call(message: dict) -> str:
    try:
        return _reply(client.send(message))
    except Exception as exc:  # a handler must never raise
        return _reply({"ok": False, "error": f"Guide tool failed: {exc}"})


def point_at(args: dict, **_kwargs) -> str:
    args = _args(args)
    return _call({"op": "point", "x": args.get("x"), "y": args.get("y"), "label": args.get("label", "")})


def highlight_box(args: dict, **_kwargs) -> str:
    args = _args(args)
    return _call({"op": "box", **{k: args.get(k) for k in ("x1", "y1", "x2", "y2")}, "label": args.get("label", "")})


def clear(args: dict, **_kwargs) -> str:
    return _call({"op": "clear"})


def status(args: dict, **_kwargs) -> str:
    return _call({"op": "status"})
