"""Unified platform-agnostic client for local rig LLM endpoints."""

from .client import (
    DEFAULT_BASE_URL,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT_SEC,
    RigConfig,
    RigError,
    RigResponse,
    ask_rig,
    check_health,
    load_rig_config,
    parse_env_file,
)

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT_SEC",
    "RigConfig",
    "RigError",
    "RigResponse",
    "ask_rig",
    "check_health",
    "load_rig_config",
    "parse_env_file",
]
