"""Vikunja webhook handler -> session-bridge 2.0 wake-up adapter."""

from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from typing import Any

from bridge.store import MAX_MESSAGE_LENGTH, SessionBridge

from .config import DEFAULT_NEEDS_HUMAN_LABEL, KanbanError

_AGENT_TAG_RE = re.compile(r"\[agent:([a-zA-Z0-9._\-]{1,64})\]")
_HANDLED_EVENTS = {
    "task.comment.created",
    "task.updated",
    "task.created",
}


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _parse_int_id(value: Any, field: str) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise KanbanError("validation", f"некорректный числовой идентификатор в {field}") from exc


def verify_signature(raw_body: bytes, signature: str | None, secret: str | None) -> bool:
    """Verify HMAC-SHA256 webhook signature (X-Vikunja-Signature / X-Signature-256)."""
    if not secret:
        return True
    if not signature:
        return False
    provided = signature.strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), provided.lower())


def _extract_recipient(task: dict[str, Any], comment: dict[str, Any] | None, default_recipient: str) -> str:
    sources = [
        str((comment or {}).get("comment") or ""),
        str(task.get("description") or ""),
        str(task.get("title") or ""),
    ]
    for text in sources:
        match = _AGENT_TAG_RE.search(text)
        if match:
            return match.group(1)
    return default_recipient


def _extract_labels(task: dict[str, Any]) -> list[str]:
    raw = task.get("labels") or []
    result: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("title"):
                result.append(str(item["title"]).strip())
            elif isinstance(item, str) and item.strip():
                result.append(item.strip())
    return result


def handle_webhook_event(
    payload: dict[str, Any],
    bridge: SessionBridge,
    *,
    default_recipient: str = "coordinator",
    sender: str = "kanban-webhook",
    needs_human_label: str = DEFAULT_NEEDS_HUMAN_LABEL,
) -> dict[str, Any]:
    """Translate a Vikunja webhook payload into a session-bridge notification."""
    if not isinstance(payload, dict):
        raise KanbanError("validation", "webhook payload должен быть JSON-объектом")

    event_name = str(payload.get("event_name") or "").strip()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    task = data.get("task") if isinstance(data.get("task"), dict) else {}
    comment = data.get("comment") if isinstance(data.get("comment"), dict) else None
    doer = data.get("doer") if isinstance(data.get("doer"), dict) else {}

    if event_name not in _HANDLED_EVENTS:
        return {
            "ok": True,
            "action": "ignored",
            "reason": f"событие {event_name or 'unknown'} не требует пробуждения агента",
        }

    task_id = _parse_int_id(task.get("id"), "data.task.id")
    if task_id <= 0:
        raise KanbanError("validation", "в webhook payload отсутствует data.task.id")

    title = str(task.get("title") or f"Task #{task_id}").strip()
    labels = _extract_labels(task)
    recipient = _extract_recipient(task, comment, default_recipient)
    actor = str(doer.get("username") or doer.get("name") or "").strip()
    event_time = str(payload.get("time") or "").strip()

    if event_name == "task.comment.created":
        comment_id = _parse_int_id((comment or {}).get("id"), "data.comment.id")
        comment_text = str((comment or {}).get("comment") or "").strip()
        summary = f"Vikunja #{task_id}: новый комментарий — {title}"[:180]
        lines = [f"[vikunja:{event_name}] #{task_id} {title}"]
        if actor:
            lines.append(f"Author: {actor}")
        if labels:
            lines.append(f"Labels: {', '.join(labels)}")
        if comment_text:
            lines.append(f"Comment: {comment_text}")
        idempotency_key = f"vikunja:comment:{task_id}:{comment_id or event_time}"
    elif event_name == "task.updated":
        has_needs_human = any(lbl.casefold() == needs_human_label.casefold() for lbl in labels)
        state = "done" if task.get("done") else ("needs-human" if has_needs_human else "open")
        summary = f"Vikunja #{task_id} ({state}): {title}"[:180]
        lines = [f"[vikunja:{event_name}] #{task_id} {title}", f"State: {state}"]
        if actor:
            lines.append(f"Actor: {actor}")
        if labels:
            lines.append(f"Labels: {', '.join(labels)}")
        stamp = str(task.get("updated") or event_time or "0")
        idempotency_key = f"vikunja:updated:{task_id}:{stamp}"
    else:
        summary = f"Vikunja #{task_id} создана: {title}"[:180]
        lines = [f"[vikunja:{event_name}] #{task_id} {title}"]
        if actor:
            lines.append(f"Actor: {actor}")
        if labels:
            lines.append(f"Labels: {', '.join(labels)}")
        idempotency_key = f"vikunja:created:{task_id}"

    body = "\n".join(lines)
    if len(body) > MAX_MESSAGE_LENGTH:
        body = body[: MAX_MESSAGE_LENGTH - 3] + "..."

    record = bridge.enqueue(
        sender=sender,
        recipient=recipient,
        message=body,
        summary=summary,
        kind="task",
        idempotency_key=idempotency_key,
    )
    return {
        "ok": True,
        "action": "duplicate" if record.get("duplicate") else "enqueued",
        "event_name": event_name,
        "task_id": task_id,
        "recipient": recipient,
        "message": record,
    }


def serve_webhook(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: Path | None = None,
    default_recipient: str = "coordinator",
    secret: str | None = None,
    needs_human_label: str = DEFAULT_NEEDS_HUMAN_LABEL,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer that receives Vikunja webhooks and writes to SessionBridge."""
    if host not in _LOOPBACK_HOSTS and not secret:
        raise KanbanError(
            "config-error",
            "для прослушивания webhook вне loopback требуется ONEAM_KANBAN_WEBHOOK_SECRET",
        )
    bridge = SessionBridge(db_path=db_path)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") in ("", "/health"):
                self._send_json(200, {"ok": True, "service": "oneam-kanban-webhook"})
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid Content-Length"})
                return
            if length <= 0 or length > 1_048_576:
                self._send_json(413, {"ok": False, "error": "payload size out of bounds"})
                return
            raw = self.rfile.read(length)
            signature = self.headers.get("X-Vikunja-Signature") or self.headers.get("X-Signature-256")
            if not verify_signature(raw, signature, secret):
                self._send_json(401, {"ok": False, "error": "invalid webhook signature"})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid JSON"})
                return
            try:
                result = handle_webhook_event(
                    payload,
                    bridge,
                    default_recipient=default_recipient,
                    needs_human_label=needs_human_label,
                )
            except KanbanError as exc:
                self._send_json(400, exc.to_dict())
                return
            self._send_json(200, result)

    return ThreadingHTTPServer((host, int(port)), _Handler)
