"""Pluggable SessionAdapter registry for oneam handoff auto."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Mapping, Sequence

from ..models import SessionAdapter
from .antigravity import AntigravityAdapter
from .codex import CodexAdapter
from .push import PushInboxAdapter, submit_handoff_delta

AdapterFactory = Callable[..., SessionAdapter]

_ADAPTER_REGISTRY: dict[str, AdapterFactory] = {
    "antigravity": AntigravityAdapter,
    "codex": CodexAdapter,
    "push": PushInboxAdapter,
}


def register_adapter(name: str, factory: AdapterFactory) -> None:
    """Register a custom SessionAdapter factory without modifying core logic."""
    key = name.strip().lower()
    if not key:
        raise ValueError("adapter name must be nonempty")
    _ADAPTER_REGISTRY[key] = factory


def list_registered_adapters() -> list[str]:
    return sorted(_ADAPTER_REGISTRY.keys())


def build_adapters(
    names: Sequence[str] | None = None,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[SessionAdapter]:
    """Instantiate requested (or all registered) adapters."""
    selected = list(names) if names else sorted(_ADAPTER_REGISTRY.keys())
    adapters: list[SessionAdapter] = []
    for raw_name in selected:
        key = raw_name.strip().lower()
        if key not in _ADAPTER_REGISTRY:
            known = ", ".join(sorted(_ADAPTER_REGISTRY))
            raise ValueError(f"неизвестный адаптер {raw_name!r}; доступные: {known}")
        adapters.append(_ADAPTER_REGISTRY[key](home=home, env=env))
    return adapters


__all__ = [
    "AntigravityAdapter",
    "CodexAdapter",
    "PushInboxAdapter",
    "build_adapters",
    "list_registered_adapters",
    "register_adapter",
    "submit_handoff_delta",
]
