"""Adapter connecting local session-bridge 2.0 with optional external oneam-bridge CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Callable

from .store import MAX_MESSAGE_LENGTH, BridgeError, SessionBridge

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def oneam_bridge_binary() -> str | None:
    configured = os.environ.get("ONEAM_BRIDGE_BIN")
    if configured:
        return configured
    return shutil.which("oneam-bridge")


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


def _format_handoff_message(item: dict[str, Any]) -> tuple[str, str]:
    handoff_id = str(item.get("id") or "unknown")
    title = str(item.get("title") or f"Bridge handoff {handoff_id}").strip()
    summary = str(item.get("summary") or "").strip()
    direction = str(item.get("direction") or "").strip()
    action = str(item.get("requested_action") or "").strip()
    done = str(item.get("done_criteria") or "").strip()

    lines = [f"[oneam-bridge #{handoff_id}] {title}"]
    if direction:
        lines.append(f"Direction: {direction}")
    if summary:
        lines.append(f"Summary: {summary}")
    if action:
        lines.append(f"Requested action: {action}")
    if done:
        lines.append(f"Done criteria: {done}")

    body = "\n".join(lines)
    if len(body) > MAX_MESSAGE_LENGTH:
        body = body[: MAX_MESSAGE_LENGTH - 3] + "..."
    return title[:180], body


def pull_from_oneam_bridge(
    bridge: SessionBridge,
    *,
    recipient: str,
    direction: str | None = None,
    status: str = "pending",
    limit: int = 20,
    sender: str = "oneam-bridge",
    runner: Runner = _default_runner,
    binary: str | None = None,
) -> dict[str, Any]:
    exe = binary or oneam_bridge_binary()
    if not exe:
        raise BridgeError("команда oneam-bridge не найдена в PATH (задайте ONEAM_BRIDGE_BIN)")

    cmd = [exe, "list", "--status", status, "--limit", str(limit), "--full"]
    if direction:
        cmd.extend(["--direction", direction])

    try:
        proc = runner(cmd)
    except OSError as exc:
        raise BridgeError(f"не удалось запустить {exe}: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise BridgeError(f"oneam-bridge list завершился с ошибкой: {detail[:300]}")

    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise BridgeError("oneam-bridge list вернул невалидный JSON") from exc

    items: list[dict[str, Any]]
    if isinstance(payload, list):
        items = [x for x in payload if isinstance(x, dict)]
    elif isinstance(payload, dict):
        raw_list = payload.get("handoffs") or payload.get("items") or payload.get("data") or []
        items = [x for x in raw_list if isinstance(x, dict)]
    else:
        items = []

    imported: list[dict[str, Any]] = []
    duplicates = 0
    for item in items:
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        title, body = _format_handoff_message(item)
        record = bridge.enqueue(
            sender=sender,
            recipient=recipient,
            message=body,
            summary=title,
            kind="task",
            idempotency_key=f"oneam-bridge:{item_id}",
        )
        if record.get("duplicate"):
            duplicates += 1
        else:
            imported.append(record)

    return {
        "ok": True,
        "fetched": len(items),
        "imported": len(imported),
        "duplicates": duplicates,
        "messages": imported,
    }


def push_to_oneam_bridge(
    *,
    direction: str,
    title: str,
    summary: str,
    action: str | None = None,
    done: str | None = None,
    idempotency_key: str | None = None,
    runner: Runner = _default_runner,
    binary: str | None = None,
) -> dict[str, Any]:
    exe = binary or oneam_bridge_binary()
    if not exe:
        raise BridgeError("команда oneam-bridge не найдена в PATH (задайте ONEAM_BRIDGE_BIN)")

    cmd = [exe, "push", "--direction", direction, "--title", title, "--summary", summary]
    if action:
        cmd.extend(["--action", action])
    if done:
        cmd.extend(["--done", done])
    if idempotency_key:
        cmd.extend(["--idempotency-key", idempotency_key])

    try:
        proc = runner(cmd)
    except OSError as exc:
        raise BridgeError(f"не удалось запустить {exe}: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise BridgeError(f"oneam-bridge push завершился с ошибкой: {detail[:300]}")

    out = proc.stdout.strip()
    try:
        parsed = json.loads(out) if out else {}
    except ValueError:
        parsed = {"raw": out}
    return {"ok": True, "result": parsed}
