"""Configuration models and TOML loader for Skydive."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


SafetyMode = Literal["strict", "confirm", "auto"]


MODEL_PRESETS: dict[str, dict[str, object]] = {
    "qwen397b": {
        "model": "Qwen3.5-397B-A17B",
        "max_tokens": 4096,
    },
    "qwen122b": {
        "model": "Qwen3.5-122B-A10B",
        "max_tokens": 4096,
    },
    "qwen4": {
        "model": "Qwen4-35B-A3B",
        "max_tokens": 4096,
    },
}


class LLMConfig(BaseModel):
    base_url: str = "http://127.0.0.1:8000/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen3.5-397B-A17B"
    max_tokens: int = Field(default=4096, ge=256)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    fast_mode: bool = False
    timeout_seconds: float = Field(default=90.0, gt=0.0)
    auto_compact_tokens: int = Field(default=80000, ge=4000)


class MCPServerConfig(BaseModel):
    name: str
    transport: Literal["stdio", "http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True


class PerceptionConfig(BaseModel):
    max_image_width: int = Field(default=1024, ge=320, le=3840)
    jpeg_quality: int = Field(default=75, ge=30, le=100)
    min_frame_diff: float = Field(default=0.005, ge=0.0, le=1.0)
    max_som_elements: int = Field(default=60, ge=1, le=200)
    vision_window_size: int = Field(default=4, ge=1, le=10)


class SafetyConfig(BaseModel):
    mode: SafetyMode = "confirm"
    dry_run: bool = False
    max_steps: int = Field(default=25, ge=1, le=200)
    max_consecutive_same_action: int = Field(default=3, ge=2, le=20)
    max_consecutive_errors: int = Field(default=3, ge=1, le=20)
    failsafe_corner_px: int = Field(default=5, ge=0, le=50)
    enable_global_killswitch: bool = True
    block_password_fields: bool = True
    sensitive_apps: list[str] = Field(
        default_factory=lambda: [
            "Keychain Access",
            "Passwords",
            "1Password",
            "System Settings",
            "System Preferences",
            "Terminal",
        ]
    )


class RuntimeConfig(BaseModel):
    runs_dir: str = "runs"
    post_action_delay_ms: int = Field(default=100, ge=0, le=5000)
    shell_timeout_seconds: float = Field(default=30.0, gt=0.0)


class SkydiveConfig(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)

    @classmethod
    def load(
        cls,
        config_path: str | Path | None = None,
        preset: str | None = None,
    ) -> "SkydiveConfig":
        data: dict[str, object] = {}
        if config_path:
            path = Path(config_path)
            if path.exists():
                with path.open("rb") as f:
                    data = tomllib.load(f)
        else:
            default_path = Path("config.toml")
            if default_path.exists():
                with default_path.open("rb") as f:
                    data = tomllib.load(f)

        cfg = cls.model_validate(data)

        # Environment overrides
        if env_url := os.getenv("SKYDIVE_BASE_URL"):
            cfg.llm.base_url = env_url
        if env_key := os.getenv("SKYDIVE_API_KEY"):
            cfg.llm.api_key = env_key
        if env_model := os.getenv("SKYDIVE_MODEL"):
            cfg.llm.model = env_model

        if preset:
            if preset not in MODEL_PRESETS:
                valid = ", ".join(sorted(MODEL_PRESETS))
                raise ValueError(f"Unknown preset '{preset}'. Valid presets: {valid}")
            for k, v in MODEL_PRESETS[preset].items():
                setattr(cfg.llm, k, v)

        return cfg
