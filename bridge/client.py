"""Shared transport selection. Client creation never probes or retries another backend."""

from dataclasses import replace
import os
from pathlib import Path
from typing import Mapping

from .http_transport import RemoteSessionBridge, load_remote_config
from .store import BridgeError, SessionBridge, default_db_path

BridgeClient = SessionBridge | RemoteSessionBridge


def open_bridge(
    *,
    db: Path | None = None,
    url: str | None = None,
    token: str | None = None,
    home: Path | None = None,
    timeout_sec: float | None = None,
    env: Mapping[str, str] | None = None,
    legacy_url: str | None = None,
) -> BridgeClient:
    if db is not None:
        if url is not None:
            raise BridgeError("ERROR: --db и --url несовместимы")
        return SessionBridge(db_path=db)
    if url is not None and not url.strip():
        raise BridgeError("ERROR: пустой URL Bridge")
    cfg = load_remote_config(url=url, token=token, home=home, timeout_sec=timeout_sec, env=env, strict=True)
    mode = "server" if url is not None else cfg.mode
    if mode not in ("", "local", "server"):
        raise BridgeError("ERROR: bridge_mode должен быть local или server")
    if mode == "server" and not cfg.url:
        raise BridgeError("ERROR: для server требуется URL Bridge")
    if mode != "local" and cfg.url:
        return RemoteSessionBridge(cfg)
    source = os.environ if env is None else env
    if not mode and legacy_url and not source.get("ONEAM_BRIDGE_DB"):
        return RemoteSessionBridge(replace(cfg, url=legacy_url))
    return SessionBridge(db_path=default_db_path(home, env=env))
