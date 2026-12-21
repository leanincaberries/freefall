"""Delegate: Claude (or any MCP client) hands Hermes a whole task and gets back a short report.

Hermes does the work on a cheap or local model; Freefall times it, routes Hermes's approvals to the
user, optionally checks the screen with a cheap vision model, and returns a few lines of text.
"""

from .runner import Delegate, DelegateReport

__all__ = ["Delegate", "DelegateReport"]
