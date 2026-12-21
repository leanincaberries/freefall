"""Tool schemas the model sees. Coordinates are fractions of the screen: 0,0 top-left, 1,1 bottom-right."""

_FRACTION = {"type": "number", "minimum": 0, "maximum": 1}
_LABEL = {"type": "string", "maxLength": 120, "description": "Short instruction shown beside the mark, e.g. 'Click Save'."}

POINT_AT = {
    "name": "guide_point_at",
    "description": (
        "Guide mode: draw a pointer on the user's screen at the spot they should click, with a short label. "
        "This only draws. It does not click, move the mouse or type; the user does that. "
        "x and y are fractions of the screen width and height (0 to 1) taken from the latest screenshot."
    ),
    "parameters": {
        "type": "object",
        "properties": {"x": _FRACTION, "y": _FRACTION, "label": _LABEL},
        "required": ["x", "y"],
    },
}

HIGHLIGHT_BOX = {
    "name": "guide_highlight_box",
    "description": (
        "Guide mode: draw a box around an area of the user's screen, with a short label. Only draws. "
        "Corners are fractions of the screen (0 to 1): x1,y1 top-left and x2,y2 bottom-right."
    ),
    "parameters": {
        "type": "object",
        "properties": {"x1": _FRACTION, "y1": _FRACTION, "x2": _FRACTION, "y2": _FRACTION, "label": _LABEL},
        "required": ["x1", "y1", "x2", "y2"],
    },
}

CLEAR = {
    "name": "guide_clear",
    "description": "Guide mode: remove every pointer and box from the user's screen.",
    "parameters": {"type": "object", "properties": {}},
}

STATUS = {
    "name": "guide_status",
    "description": "Guide mode: check whether the Freefall overlay is running and which marks are on screen.",
    "parameters": {"type": "object", "properties": {}},
}
