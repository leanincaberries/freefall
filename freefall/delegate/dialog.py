"""Approval dialog for delegated tasks: Hermes's approvals go to the user, never to the delegating model."""

from __future__ import annotations

import subprocess
import sys

from ..llm import ToolCall

# The label is Hermes's text (it may quote screen or web content): it is passed as an argument, never
# spliced into the script, so it cannot change what the dialog does.
_SCRIPT = """on run argv
  set r to display dialog (item 1 of argv) with title "Freefall: Hermes asks" buttons {"Deny", "Allow once"} \
default button "Deny" cancel button "Deny" giving up after (item 2 of argv as integer) with icon caution
  if gave up of r then return "timeout"
  return button returned of r
end run"""


def ask_dialog(call: ToolCall, label: str, timeout_s: int = 120) -> str:
    """'yes' only when the user presses Allow once; anything else (Deny, timeout, no display) is 'no'."""
    if sys.platform != "darwin":
        return "no"
    text = f"A delegated task wants to:\n\n{label[:600]}"
    try:
        out = subprocess.run(["osascript", "-e", _SCRIPT, text, str(int(timeout_s))], capture_output=True,
                             text=True, timeout=timeout_s + 15)
    except (OSError, subprocess.TimeoutExpired):
        return "no"
    return "yes" if out.returncode == 0 and out.stdout.strip() == "Allow once" else "no"
