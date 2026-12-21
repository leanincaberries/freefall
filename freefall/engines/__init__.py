"""Engines behind the panel: the local vision loop, or Hermes Agent over ACP."""

from __future__ import annotations


def make_engine(cfg, **kwargs):
    """The engine the config asks for. All share the Agent API (run/stop/reset/set_mode/info)."""
    engine = str(cfg.agent.get("engine", "local")).lower()
    if engine in ("local", "hermes") and cfg.agent.get("orchestrate"):
        from ..orchestrator.coordinator import Coordinator  # Hermes or the local loop does the steps

        return Coordinator(cfg, **kwargs)
    if engine == "hermes":
        from .hermes import HermesEngine

        return HermesEngine(cfg, **kwargs)
    if engine != "local":
        raise ValueError(f"unknown engine {engine!r} (local | hermes)")
    from ..agent import Agent

    return Agent(cfg, **kwargs)
