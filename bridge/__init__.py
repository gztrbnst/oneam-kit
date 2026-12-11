"""Platform-agnostic session-bridge 2.0 (SQLite managed queue + optional oneam-bridge adapter)."""

from .ext_adapter import oneam_bridge_binary, pull_from_oneam_bridge, push_to_oneam_bridge
from .store import (
    DEFAULT_BUDGET,
    MAX_MESSAGE_LENGTH,
    VALID_KINDS,
    BridgeError,
    SessionBridge,
    default_db_path,
    format_delivery_context,
    wake_body,
)

__all__ = [
    "DEFAULT_BUDGET",
    "MAX_MESSAGE_LENGTH",
    "VALID_KINDS",
    "BridgeError",
    "SessionBridge",
    "default_db_path",
    "format_delivery_context",
    "oneam_bridge_binary",
    "pull_from_oneam_bridge",
    "push_to_oneam_bridge",
    "wake_body",
]
