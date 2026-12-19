"""Platform-agnostic session-bridge 2.0 (SQLite managed queue + HTTP transport + optional oneam-bridge adapter)."""

from .ext_adapter import oneam_bridge_binary, pull_from_oneam_bridge, push_to_oneam_bridge
from .http_transport import (
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    DEFAULT_HTTP_TIMEOUT_SEC,
    BridgeRemoteConfig,
    RemoteSessionBridge,
    load_remote_config,
    serve_bridge,
    verify_bearer_token,
)
from .storage import BridgeStorage
from .sqlite_storage import SQLiteStorage
from .store import (
    DEFAULT_BUDGET,
    MAX_MESSAGE_LENGTH,
    VALID_HARNESSES,
    VALID_KINDS,
    BridgeError,
    SessionBridge,
    default_db_path,
    format_delivery_context,
    wake_body,
)

__all__ = [
    "DEFAULT_BUDGET",
    "DEFAULT_HTTP_HOST",
    "DEFAULT_HTTP_PORT",
    "DEFAULT_HTTP_TIMEOUT_SEC",
    "MAX_MESSAGE_LENGTH",
    "VALID_HARNESSES",
    "VALID_KINDS",
    "BridgeError",
    "BridgeRemoteConfig",
    "RemoteSessionBridge",
    "SessionBridge",
    "BridgeStorage",
    "SQLiteStorage",
    "default_db_path",
    "format_delivery_context",
    "load_remote_config",
    "oneam_bridge_binary",
    "pull_from_oneam_bridge",
    "push_to_oneam_bridge",
    "serve_bridge",
    "verify_bearer_token",
    "wake_body",
]
