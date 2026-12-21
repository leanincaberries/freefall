"""Freefall Guide mode as a Hermes plugin: draw-only tools that forward to the Freefall overlay."""

from __future__ import annotations

from . import schemas, tools

TOOLSET = "freefall_guide"

TOOLS = (
    (schemas.POINT_AT, tools.point_at),
    (schemas.HIGHLIGHT_BOX, tools.highlight_box),
    (schemas.CLEAR, tools.clear),
    (schemas.STATUS, tools.status),
)


def register(ctx) -> None:
    for schema, handler in TOOLS:
        ctx.register_tool(name=schema["name"], toolset=TOOLSET, schema=schema, handler=handler)
