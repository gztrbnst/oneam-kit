"""HTTP transport (server + remote client) for cross-machine session-bridge 2.0."""

from __future__ import annotations

from dataclasses import dataclass, field
import hmac
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from .access import allow_post, load_clients
from .store import DEFAULT_BUDGET, DEFAULT_OFFER_LIMIT, DEFAULT_SESSION_TTL_SEC, BridgeError, SessionBridge

DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8766
DEFAULT_HTTP_TIMEOUT_SEC = 10.0
MAX_HTTP_BODY_BYTES = 262_144  # 256 KiB

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_SECRET_SANITIZE_RE = re.compile(
    r"(?i)(?:authorization\s*[:=]\s*(?:bearer\s+)?[^\s,;\"']+|"
    r"bearer\s+[A-Za-z0-9._\-+/=]+|"
    r"(?:api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;\"']+)"
)


def sanitize_detail(text: str, *, limit: int = 400) -> str:
    cleaned = _SECRET_SANITIZE_RE.sub("[REDACTED]", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def strip_url_credentials(url: str) -> str:
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    netloc = parts.hostname or ""
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _read_config_json(home: Path, *, strict: bool = False) -> dict[str, Any]:
    path = home / ".config/oneam/config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, ValueError):
        if strict:
            raise BridgeError("ERROR: не удалось прочитать конфигурацию Bridge") from None
        return {}


@dataclass(frozen=True)
class BridgeRemoteConfig:
    url: str = ""
    token: str | None = field(default=None, repr=False)
    timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC
    mode: str = ""

    def safe_dict(self) -> dict[str, Any]:
        return {
            "url": strip_url_credentials(self.url),
            "token_configured": bool(self.token),
            "timeout_sec": self.timeout_sec,
        }


def load_remote_config(
    *,
    url: str | None = None,
    token: str | None = None,
    timeout_sec: float | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    strict: bool = False,
) -> BridgeRemoteConfig:
    base_home = (home or Path.home()).expanduser()
    env_map = env if env is not None else os.environ
    file_env = parse_env_file(base_home / ".config/oneam/bridge.env")
    cfg_json = _read_config_json(base_home, strict=strict)
    mode = (
        env_map.get("ONEAM_BRIDGE_MODE", "").strip()
        or file_env.get("ONEAM_BRIDGE_MODE", "").strip()
        or cfg_json.get("bridge_mode", "")
    )
    if strict and not url and mode != "local" and "bridge_url" in cfg_json:
        if not isinstance(cfg_json["bridge_url"], str) and not (
            env_map.get("ONEAM_BRIDGE_URL") or file_env.get("ONEAM_BRIDGE_URL")
        ):
            raise BridgeError("ERROR: некорректный bridge_url")

    resolved_url = (
        url
        or env_map.get("ONEAM_BRIDGE_URL")
        or file_env.get("ONEAM_BRIDGE_URL")
        or (cfg_json.get("bridge_url") if isinstance(cfg_json.get("bridge_url"), str) else "")
        or ""
    ).strip().rstrip("/")

    resolved_token = (
        token
        or env_map.get("ONEAM_BRIDGE_TOKEN")
        or file_env.get("ONEAM_BRIDGE_TOKEN")
        or None
    )
    if resolved_token is not None:
        resolved_token = resolved_token.strip() or None

    raw_timeout = (
        timeout_sec
        if timeout_sec is not None
        else env_map.get("ONEAM_BRIDGE_TIMEOUT") or file_env.get("ONEAM_BRIDGE_TIMEOUT")
    )
    resolved_timeout = DEFAULT_HTTP_TIMEOUT_SEC
    if raw_timeout is not None and str(raw_timeout).strip():
        try:
            parsed = float(raw_timeout)
            if parsed > 0:
                resolved_timeout = parsed
        except (TypeError, ValueError):
            pass

    return BridgeRemoteConfig(
        url=resolved_url,
        token=resolved_token,
        timeout_sec=resolved_timeout,
        mode=mode,
    )


def verify_bearer_token(header: str | None, expected: str | None) -> bool:
    """Verify Authorization: Bearer <token> using constant-time comparison."""
    if not expected:
        return True
    if not header:
        return False
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip().encode(), expected.encode())


def _validate_http_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    try:
        parts = urlsplit(cleaned)
        if parts.scheme in ("http", "https") and parts.hostname and parts.port != 0:
            return cleaned
    except ValueError:
        pass
    raise BridgeError("ERROR: некорректный URL Bridge")


def _rows(payload: Any, key: str) -> list[dict[str, Any]]:
    rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise BridgeError("ERROR: некорректный список в ответе HTTP Bridge")
    return rows


class PendingFilterUnsupported(BridgeError):
    """Server predates filtering before the history limit."""


class RemoteSessionBridge:
    """HTTP client implementing the SessionBridge interface against a remote `oneam bridge serve`."""

    def __init__(
        self,
        config: BridgeRemoteConfig | None = None,
        *,
        url: str | None = None,
        token: str | None = None,
        timeout_sec: float | None = None,
    ) -> None:
        cfg = config or load_remote_config(url=url, token=token, timeout_sec=timeout_sec)
        self.base_url = _validate_http_url(cfg.url)
        self.token = cfg.token
        self.timeout_sec = cfg.timeout_sec

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if query:
            filtered = {k: str(v) for k, v in query.items() if v is not None and v != ""}
            if filtered:
                url = f"{url}?{urlencode(filtered)}"

        headers = {"Accept": "application/json"}

        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        try:
            req = Request(url, data=data, headers=headers, method=method)
            if self.token:
                req.add_unredirected_header("Authorization", f"Bearer {self.token}")
            with urlopen(req, timeout=self.timeout_sec) as resp:
                response = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            exc.close()
            raise BridgeError(f"ERROR: Bridge HTTP {exc.code}") from None
        except (URLError, OSError, ValueError, HTTPException):
            raise BridgeError("ERROR: HTTP Bridge недоступен или вернул некорректный ответ") from None
        if not isinstance(response, dict) or response.get("ok") is False or "error" in response:
            raise BridgeError("ERROR: отказ HTTP Bridge")
        return response

    def monitor(self) -> dict[str, Any]:
        data = self._request("GET", "/v1/monitor")
        counts = {"total", "stops", "live_sessions"}
        invalid = BridgeError("ERROR: invalid Bridge monitor response")
        if set(data) != counts | {"by_pair", "items"} or any(
            type(data[k]) is not int or data[k] < 0 for k in counts
        ):
            raise invalid
        items, pairs = _rows(data, "items"), _rows(data, "by_pair")
        if (len(items) != min(data["total"], 10) or data["stops"] > data["total"]
                or len(pairs) > 10 or bool(pairs) != bool(items)):
            raise invalid
        for group, extra, fields in (
            (pairs, "cnt", {"sender", "recipient", "state"}),
            (items, "active_stop", {"id", "sender", "recipient", "kind", "state", "summary"}),
        ):
            for row in group:
                if set(row) != fields | {extra} or any(not isinstance(row[k], str) for k in fields):
                    raise invalid
        if any(type(r["cnt"]) is not int or r["cnt"] <= 0 for r in pairs):
            raise invalid
        if any(type(r["active_stop"]) is not bool or len(r["id"]) > 8 or len(r["summary"]) > 90 for r in items):
            raise invalid
        return data

    def health(self) -> dict[str, Any]:
        payload = self._request("GET", "/health")
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise BridgeError("ERROR: некорректный ответ /health")
        return payload

    def register_session(
        self,
        session_id: str,
        *,
        harness: str = "other",
        role: str = "worker",
        workspace: str = "",
        pid: int | None = None,
        transcript: str | None = None,
        metadata: dict[str, Any] | None = None,
        ttl_sec: int = DEFAULT_SESSION_TTL_SEC,
        now: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": session_id,
            "harness": harness,
            "role": role,
            "workspace": workspace,
            "pid": pid,
            "transcript": transcript,
            "metadata": metadata,
            "ttl_sec": ttl_sec,
        }
        return self._request("POST", "/v1/sessions/register", body=payload)

    def list_sessions(self, *, include_stale: bool = False, now: int | None = None) -> list[dict[str, Any]]:
        payload = self._request("GET", "/v1/sessions", query={"all": "1" if include_stale else "0"})
        return _rows(payload, "sessions")

    def enqueue(
        self,
        *,
        sender: str,
        recipient: str,
        message: str,
        summary: str = "",
        kind: str = "task",
        topic: str | None = None,
        revision: int | None = None,
        supersedes: str | None = None,
        expires_at: str | None = None,
        idempotency_key: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sender": sender,
            "recipient": recipient,
            "message": message,
            "summary": summary,
            "kind": kind,
            "topic": topic,
            "revision": revision,
            "supersedes": supersedes,
            "expires_at": expires_at,
            "idempotency_key": idempotency_key,
        }
        return self._request("POST", "/v1/messages/send", body=payload)

    def offer(
        self,
        recipient: str,
        *,
        budget: int = DEFAULT_BUDGET,
        sender: str | None = None,
        limit: int = DEFAULT_OFFER_LIMIT,
        now: int | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"recipient": recipient, "budget": budget, "limit": limit}
        if sender is not None:
            body["sender"] = sender
        payload = self._request(
            "POST",
            "/v1/messages/offer",
            body=body,
        )
        return _rows(payload, "messages")

    def acknowledge(
        self,
        recipient: str,
        message_id: str,
        *,
        evidence: dict[str, Any] | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/messages/ack",
            body={
                "recipient": recipient,
                "message_id": message_id,
                "evidence": evidence,
            },
        )

    def active_stops(self, recipient: str) -> list[dict[str, Any]]:
        payload = self._request("GET", "/v1/stops", query={"recipient": recipient})
        return _rows(payload, "stops")

    def status(
        self,
        actor: str | None = None,
        *,
        recipient: str | None = None,
        message_id: str | None = None,
        pending_only: bool = False,
        now: int | None = None,
    ) -> list[dict[str, Any]]:
        payload = self._request(
            "GET",
            "/v1/messages/status",
            query={"actor": actor, "recipient": recipient, "id": message_id,
                   "pending_only": "1" if pending_only else None},
        )
        messages = _rows(payload, "messages")
        if pending_only and payload.get("pending_only") is not True:
            raise PendingFilterUnsupported("HTTP bridge does not support pending_only")
        return messages

    def cancel(
        self,
        actor: str,
        message_id: str,
        reason: str,
        *,
        now: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/messages/cancel",
            body={"actor": actor, "message_id": message_id, "reason": reason},
        )

    def cancel_bulk(
        self,
        *,
        sender: str,
        recipient: str | None = None,
        reason: str = "bulk cancel",
        now: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"sender": sender, "reason": reason}
        if recipient is not None:
            body["recipient"] = recipient
        return self._request("POST", "/v1/messages/cancel", body=body)

    def peek_inbox(
        self,
        recipients: list[str],
        *,
        limit: int = 5,
        now: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        cleaned = [r.strip() for r in recipients if isinstance(r, str) and r.strip()]
        if not cleaned:
            return [], False
        payload = self._request(
            "GET",
            "/v1/inbox",
            query={"recipients": ",".join(cleaned), "limit": str(limit)},
        )
        messages = _rows(payload, "messages")
        if not isinstance(payload.get("has_more"), bool):
            raise BridgeError("ERROR: отсутствует признак has_more")
        return messages, payload["has_more"]


    def reserve_wake(self, recipient: str, *, retry: bool = False, now: int | None = None) -> str | None:
        result = self._request("POST", "/v1/wakes/reserve", body={"recipient": recipient, "retry": retry})
        if "token" not in result or (result["token"] is not None and not isinstance(result["token"], str)):
            raise BridgeError("invalid wake response")
        return result["token"]

    def finish_wake(self, recipient: str, token: str, *, transport: str = "none",
                    native_id: str | None = None, error: str | None = None,
                    uncertain: bool = False, now: int | None = None) -> None:
        result = self._request("POST", "/v1/wakes/finish", body={
            "recipient": recipient, "token": token, "transport": transport,
            "native_id": native_id, "error": error, "uncertain": uncertain,
        })
        if result.get("ok") is not True:
            raise BridgeError("invalid wake response")

    def observe_wake(self, recipient: str, prompt: str) -> bool:
        if not isinstance(prompt, str):
            return False
        match = re.match(r"BRIDGE-WAKE:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12};", prompt)
        if not match:
            return False
        marker = match.group(0)
        result = self._request("POST", "/v1/wakes/observe", body={"recipient": recipient, "marker": marker})
        if not isinstance(result.get("observed"), bool):
            raise BridgeError("invalid wake response")
        return result["observed"]


def serve_bridge(
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    db_path: Path | None = None,
    token: str | None = None,
    clients_file: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing SessionBridge over authenticated HTTP JSON API."""
    resolved_token = token.strip() if isinstance(token, str) and token.strip() else None
    clients = load_clients(clients_file) if clients_file is not None else ()
    if clients and resolved_token:
        raise BridgeError("choose a client policy or a shared token")
    if host not in _LOOPBACK_HOSTS and not resolved_token and not clients:
        raise BridgeError(
            "для прослушивания bridge HTTP вне loopback требуется ONEAM_BRIDGE_TOKEN (--token)"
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

        def _require_auth(self) -> bool:
            header = self.headers.get("Authorization")
            self.client = None
            if clients:
                self.client = next((c for c in clients if verify_bearer_token(header, c.token)), None)
            if (clients and self.client is None) or (not clients and not verify_bearer_token(header, resolved_token)):
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return False
            return True

        def _read_json_body(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid Content-Length"})
                return None
            if length < 0 or length > MAX_HTTP_BODY_BYTES:
                self._send_json(413, {"ok": False, "error": "payload size out of bounds"})
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid JSON"})
                return None
            if not isinstance(parsed, dict):
                self._send_json(400, {"ok": False, "error": "JSON body must be an object"})
                return None
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            parsed_url = urlsplit(self.path)
            route = parsed_url.path.rstrip("/") or "/"
            qs = parse_qs(parsed_url.query, keep_blank_values=False)

            if route in ("/", "/health"):
                self._send_json(200, {"ok": True, "service": "oneam-bridge"})
                return

            if not self._require_auth():
                return

            if route == "/v1/monitor":
                if not self.client or "*" not in self.client.grants.get("monitor", ()):
                    self._send_json(403, {"ok": False})
                    return
                try:
                    snapshot = bridge.monitor()
                except (BridgeError, sqlite3.Error, OSError):
                    self._send_json(503, {"ok": False})
                    return
                self._send_json(200, snapshot)
                return

            if self.client:
                if route == "/v1/inbox":
                    addresses = qs.get("recipients", [""])[0].split(",")
                elif route == "/v1/stops":
                    addresses = qs.get("recipient", [])[:1]
                elif route == "/v1/messages/status":
                    addresses = qs.get("recipient", [])[:1] + qs.get("actor", [])[:1]
                else:
                    addresses = []
                if not self.client.allows("read", *addresses):
                    self._send_json(403, {"ok": False})
                    return

            try:
                if route == "/v1/sessions":
                    include_stale = (qs.get("all", ["0"])[0] in ("1", "true", "yes"))
                    self._send_json(200, {"sessions": bridge.list_sessions(include_stale=include_stale)})
                    return
                if route == "/v1/stops":
                    recipient = qs.get("recipient", [""])[0]
                    self._send_json(200, {"stops": bridge.active_stops(recipient)})
                    return
                if route == "/v1/messages/status":
                    actor = qs.get("actor", [None])[0]
                    recipient = qs.get("recipient", [None])[0]
                    msg_id = qs.get("id", [None])[0]
                    pending = qs.get("pending_only", [""])[0] == "1"
                    rows = bridge.status(actor, recipient=recipient, message_id=msg_id, pending_only=pending)
                    self._send_json(200, {"messages": rows, "pending_only": True} if pending else {"messages": rows})
                    return
                if route == "/v1/inbox":
                    raw_recipients = qs.get("recipients", [""])[0]
                    recipients = [item.strip() for item in raw_recipients.split(",") if item.strip()]
                    raw_limit = qs.get("limit", ["5"])[0]
                    try:
                        limit = int(raw_limit)
                    except ValueError as exc:
                        raise BridgeError("limit должен быть целым числом") from exc
                    items, has_more = bridge.peek_inbox(recipients, limit=limit)
                    self._send_json(200, {"ok": True, "messages": items, "has_more": has_more})
                    return
            except BridgeError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed_url = urlsplit(self.path)
            route = parsed_url.path.rstrip("/") or "/"

            if not self._require_auth():
                return

            payload = self._read_json_body()
            if payload is None:
                return

            if (self.client and not allow_post(self.client, route, payload)) or (
                not self.client and route.startswith("/v1/wakes/")
            ):
                self._send_json(403, {"ok": False})
                return
            try:
                if route.startswith("/v1/wakes/"):
                    recipient = payload.get("recipient")
                    if not isinstance(recipient, str) or not recipient:
                        raise BridgeError("invalid recipient")
                    if route == "/v1/wakes/reserve":
                        retry = payload.get("retry", False)
                        if not isinstance(retry, bool):
                            raise BridgeError("invalid retry")
                        self._send_json(200, {"token": bridge.reserve_wake(recipient, retry=retry)})
                    elif route == "/v1/wakes/finish":
                        token = payload.get("token")
                        transport = payload.get("transport", "none")
                        uncertain = payload.get("uncertain", False)
                        native_id, error = payload.get("native_id"), payload.get("error")
                        if not isinstance(token, str) or not token or not isinstance(transport, str) or not isinstance(
                            uncertain, bool
                        ) or any(x is not None and not isinstance(x, str) for x in (native_id, error)):
                            raise BridgeError("invalid wake result")
                        bridge.finish_wake(recipient, token, transport=transport, native_id=native_id,
                                           error=error, uncertain=uncertain)
                        self._send_json(200, {"ok": True})
                    else:
                        observed = bridge.observe_wake(recipient, payload.get("marker"))
                        self._send_json(200, {"observed": observed})
                    return
                if route == "/v1/sessions/register":
                    record = bridge.register_session(
                        str(payload.get("session_id") or ""),
                        harness=str(payload.get("harness") or "other"),
                        role=str(payload.get("role") or "worker"),
                        workspace=str(payload.get("workspace") or ""),
                        pid=payload.get("pid"),
                        transcript=payload.get("transcript"),
                        metadata=payload.get("metadata"),
                        ttl_sec=int(payload.get("ttl_sec") or DEFAULT_SESSION_TTL_SEC),
                    )
                    self._send_json(200, record)
                    return
                if route == "/v1/messages/send":
                    record = bridge.enqueue(
                        sender=str(payload.get("sender") or ""),
                        recipient=str(payload.get("recipient") or ""),
                        message=str(payload.get("message") or ""),
                        summary=str(payload.get("summary") or ""),
                        kind=str(payload.get("kind") or "task"),
                        topic=payload.get("topic"),
                        revision=payload.get("revision"),
                        supersedes=payload.get("supersedes"),
                        expires_at=payload.get("expires_at"),
                        idempotency_key=payload.get("idempotency_key"),
                    )
                    self._send_json(200, record)
                    return
                if route == "/v1/messages/offer":
                    recipient = str(payload.get("recipient") or "")
                    budget = int(payload.get("budget") or DEFAULT_BUDGET)
                    sender = payload.get("sender")
                    if sender is not None:
                        sender = str(sender)
                    raw_limit = payload.get("limit")
                    limit = DEFAULT_OFFER_LIMIT if raw_limit is None else int(raw_limit)
                    messages = bridge.offer(recipient, budget=budget, sender=sender, limit=limit)
                    stops = bridge.active_stops(recipient)
                    self._send_json(200, {"messages": messages, "stops": stops})
                    return
                if route == "/v1/messages/ack":
                    record = bridge.acknowledge(
                        str(payload.get("recipient") or ""),
                        str(payload.get("message_id") or ""),
                        evidence=payload.get("evidence"),
                    )
                    self._send_json(200, record)
                    return
                if route == "/v1/messages/cancel":
                    if payload.get("sender") and not payload.get("message_id"):
                        recipient = payload.get("recipient")
                        if recipient is not None:
                            recipient = str(recipient)
                        record = bridge.cancel_bulk(
                            sender=str(payload.get("sender") or ""),
                            recipient=recipient,
                            reason=str(payload.get("reason") or "bulk cancel"),
                        )
                        self._send_json(200, record)
                        return
                    record = bridge.cancel(
                        str(payload.get("actor") or ""),
                        str(payload.get("message_id") or ""),
                        str(payload.get("reason") or ""),
                    )
                    self._send_json(200, record)
                    return
            except (BridgeError, ValueError, TypeError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": "not found"})

    return ThreadingHTTPServer((host, int(port)), _Handler)
