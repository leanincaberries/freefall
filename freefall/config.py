"""Configuration: TOML file + environment variables + CLI overrides."""

from __future__ import annotations

import copy
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROVIDERS: dict[str, dict[str, str]] = {
    # Local, OpenAI-compatible servers
    "ollama": {"base_url": "http://localhost:11434/v1", "model": "qwen3-vl:8b"},
    "lmstudio": {"base_url": "http://localhost:1234/v1", "model": "qwen/qwen3-vl-8b"},
    "llamacpp": {"base_url": "http://localhost:8080/v1", "model": "local"},
    "vllm": {"base_url": "http://localhost:8000/v1", "model": "Qwen/Qwen3-VL-8B-Instruct"},
    # Hosted
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "qwen/qwen3-vl-235b-a22b-instruct",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    # Anything else that speaks the OpenAI chat-completions API
    "custom": {"base_url": "", "model": ""},
}

DEFAULTS: dict[str, Any] = {
    "model": {
        "provider": "ollama",
        "base_url": "",
        "model": "",
        "api_key": "",
        # auto | pixels | norm1000 | norm1
        "coordinate_space": "auto",
        # auto | native | prompt
        "tool_mode": "auto",
        "temperature": 0.0,
        "max_tokens": 1024,
        "timeout": 120,
        # Passed through verbatim to the API (e.g. OpenRouter provider routing)
        "extra_body": {},
    },
    "screen": {
        "monitor": 0,  # 0 = primary monitor, 1..n = mss monitor index
        "max_side": 1280,  # longest side of the screenshot sent to the model
        "jpeg_quality": 75,
        "keep_screenshots": 2,  # how many recent screenshots stay in context
        "grid": False,  # draw a labelled coordinate grid (helps weaker models)
        "draw_cursor": True,
        # auto | always | never : hide Freefall's own windows while capturing
        "hide_ui_during_capture": "auto",
    },
    "agent": {
        "mode": "do",  # do | guide
        "max_steps": 40,
        "action_delay": 0.05,
        "settle_delay": 0.35,  # wait after acting before the next screenshot
        "confirm": "off",  # off | all
        "pause_on_user_mouse": True,  # stop if the user grabs the mouse
        "type_via_clipboard": "auto",  # auto | always | never
        "engine": "local",  # local = Freefall's own vision loop | hermes = Hermes Agent over ACP
        # Coordinator / worker / verifier mode (do mode only; see CLAUDE.md)
        "orchestrate": False,
        "verify": True,  # check every step against a fresh screenshot
        "step_budget": 15,  # model turns a worker gets for one step
        "step_retries": 1,  # retries of a failed step before replanning
        "max_replans": 3,
        "max_plan_steps": 25,  # step attempts per request before asking the user
    },
    "hermes": {
        "command": "hermes acp",  # how to start Hermes in ACP mode
        "cwd": "~",  # working directory for Hermes sessions
        "turn_timeout": 900,  # seconds before a request is cancelled
        "model": "",  # optional: model Hermes uses for Freefall's sessions (ACP session/set_model)
    },
    "delegate": {
        "shell_model": "",  # model Hermes uses for delegated shell/file tasks; empty = Hermes's default
        "screen_model": "",  # model Hermes uses for delegated app tasks (pick one the grounding test passed)
        "check_model": "",  # vision model that checks the screen after an app task; empty = [model] model
        "max_minutes": 10,  # time limit per delegated task
    },
    "voice": {
        "stt": "local",  # local | api | off
        "whisper_model": "base.en",
        "stt_base_url": "",  # for stt = "api" (any OpenAI-compatible /audio/transcriptions)
        "stt_model": "whisper-1",
        "stt_api_key": "",
        "language": "",
        "speak": False,  # read replies aloud with the OS voice
    },
    "hotkeys": {
        "enabled": True,
        "summon": "<ctrl>+<alt>+<space>",
        "stop": "<ctrl>+<alt>+.",
    },
}


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "freefall"


def default_config_path() -> Path:
    return config_dir() / "config.toml"


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "extra_body":
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    data: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULTS))
    path: Path | None = None

    # -- convenience accessors -------------------------------------------------
    @property
    def model(self) -> dict[str, Any]:
        return self.data["model"]

    @property
    def screen(self) -> dict[str, Any]:
        return self.data["screen"]

    @property
    def agent(self) -> dict[str, Any]:
        return self.data["agent"]

    @property
    def voice(self) -> dict[str, Any]:
        return self.data["voice"]

    @property
    def hotkeys(self) -> dict[str, Any]:
        return self.data["hotkeys"]

    # -- resolved model endpoint -------------------------------------------------
    def provider(self) -> dict[str, str]:
        name = self.model.get("provider", "ollama")
        if name not in PROVIDERS:
            raise ValueError(f"Unknown provider {name!r}. Choose one of: {', '.join(PROVIDERS)}")
        return PROVIDERS[name]

    def base_url(self) -> str:
        url = self.model.get("base_url") or os.environ.get("FREEFALL_BASE_URL") or self.provider()["base_url"]
        if not url:
            raise ValueError("model.base_url is required for provider 'custom'")
        return url.rstrip("/")

    def model_name(self) -> str:
        name = self.model.get("model") or os.environ.get("FREEFALL_MODEL") or self.provider()["model"]
        if not name:
            raise ValueError("model.model is required for provider 'custom'")
        return name

    def api_key(self) -> str:
        key = self.model.get("api_key") or os.environ.get("FREEFALL_API_KEY", "")
        env = self.provider().get("api_key_env")
        if not key and env:
            key = os.environ.get(env, "")
        return key or "not-needed"  # local servers ignore the key, the SDK wants one

    def is_openrouter(self) -> bool:
        return "openrouter.ai" in self.base_url()


def load_config(path: str | os.PathLike | None = None) -> Config:
    p = Path(path) if path else default_config_path()
    data = copy.deepcopy(DEFAULTS)
    if p.exists():
        with open(p, "rb") as f:
            data = _merge(data, tomllib.load(f))
    elif path:
        raise FileNotFoundError(f"Config file not found: {p}")
    return Config(data=data, path=p if p.exists() else None)


def apply_overrides(cfg: Config, **overrides: Any) -> Config:
    """Apply CLI flags such as provider/model/base_url/mode (None = keep)."""
    m = cfg.model
    if overrides.get("provider"):
        if overrides["provider"] != m.get("provider"):
            # switching provider: don't keep a model/base_url meant for another one
            m["model"] = ""
            m["base_url"] = ""
        m["provider"] = overrides["provider"]
    for key in ("model", "base_url", "api_key", "coordinate_space", "tool_mode"):
        if overrides.get(key):
            m[key] = overrides[key]
    if overrides.get("mode"):
        cfg.agent["mode"] = overrides["mode"]
    if overrides.get("max_steps"):
        cfg.agent["max_steps"] = int(overrides["max_steps"])
    if overrides.get("confirm"):
        cfg.agent["confirm"] = overrides["confirm"]
    if overrides.get("engine"):
        cfg.agent["engine"] = overrides["engine"]
    if overrides.get("orchestrate"):
        cfg.agent["orchestrate"] = True
    return cfg
