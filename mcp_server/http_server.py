"""MCP Streamable HTTP server (JSON-RPC 2.0 over stdlib ThreadingHTTPServer)."""

from __future__ import annotations

from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import uuid

from bridge.http_transport import parse_env_file, sanitize_detail, strip_url_credentials

from .tools import MCP_TOOLS, McpToolError, McpVaultContext, call_mcp_tool, format_tool_result_text

DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 8767
DEFAULT_MCP_TIMEOUT_SEC = 10.0
MAX_MCP_BODY_BYTES = 262_144  # 256 KiB

SERVER_NAME = "oneam-mcp"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-06-18", "2025-03-26", "2024-11-05"})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class McpServerConfig:
    host: str = DEFAULT_MCP_HOST
    port: int = DEFAULT_MCP_PORT
    token: str | None = None
    url: str = ""
    timeout_sec: float = DEFAULT_MCP_TIMEOUT_SEC


def load_mcp_config(
    *,
    host: str | None = None,
    port: int | None = None,
    token: str | None = None,
    url: str | None = None,
    timeout_sec: float | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> McpServerConfig:
    base_home = (home or Path.home()).expanduser()
    env_map = env if env is not None else os.environ
    file_env = parse_env_file(base_home / ".config/oneam/mcp.env")

    resolved_host = (
        host
        or env_map.get("ONEAM_MCP_HOST")
        or file_env.get("ONEAM_MCP_HOST")
        or DEFAULT_MCP_HOST
    ).strip()

    raw_port = port if port is not None else (env_map.get("ONEAM_MCP_PORT") or file_env.get("ONEAM_MCP_PORT"))
    resolved_port = DEFAULT_MCP_PORT
    if raw_port is not None and str(raw_port).strip():
        try:
            resolved_port = int(str(raw_port).strip())
        except ValueError:
            resolved_port = DEFAULT_MCP_PORT

    resolved_token = (
        token
        or env_map.get("ONEAM_MCP_TOKEN")
        or file_env.get("ONEAM_MCP_TOKEN")
        or ""
    ).strip() or None

    resolved_url = (
        url
        or env_map.get("ONEAM_MCP_URL")
        or file_env.get("ONEAM_MCP_URL")
        or ""
    ).strip().rstrip("/")

    raw_timeout = (
        timeout_sec
        if timeout_sec is not None
        else (env_map.get("ONEAM_MCP_TIMEOUT_SEC") or file_env.get("ONEAM_MCP_TIMEOUT_SEC"))
    )
    resolved_timeout = DEFAULT_MCP_TIMEOUT_SEC
    if raw_timeout is not None and str(raw_timeout).strip():
        try:
            parsed_t = float(str(raw_timeout).strip())
            if parsed_t > 0:
                resolved_timeout = parsed_t
        except ValueError:
            pass

    return McpServerConfig(
        host=resolved_host,
        port=resolved_port,
        token=resolved_token,
        url=resolved_url,
        timeout_sec=resolved_timeout,
    )


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, *, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def handle_jsonrpc_message(
    payload: Any,
    ctx: McpVaultContext,
) -> tuple[int, dict[str, Any] | list[dict[str, Any]] | None, dict[str, str]]:
    """Process one JSON-RPC 2.0 request/notification (or batch) for MCP."""
    if isinstance(payload, list):
        if not payload:
            return 400, _jsonrpc_error(None, -32600, "Invalid Request: empty batch"), {}
        responses: list[dict[str, Any]] = []
        extra_headers: dict[str, str] = {}
        for item in payload:
            _, resp, hdrs = handle_jsonrpc_message(item, ctx)
            extra_headers.update(hdrs)
            if isinstance(resp, dict):
                responses.append(resp)
        if not responses:
            return 202, None, extra_headers
        return 200, responses, extra_headers

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return 400, _jsonrpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object"), {}

    method = payload.get("method")
    req_id = payload.get("id")
    is_notification = "id" not in payload
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}

    if not isinstance(method, str) or not method:
        return 400, _jsonrpc_error(req_id, -32600, "Invalid Request: missing method"), {}

    if method == "notifications/initialized" or method.startswith("notifications/"):
        if is_notification:
            return 202, None, {}
        return 200, _jsonrpc_result(req_id, {}), {}

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "").strip()
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        session_id = uuid.uuid4().hex
        result = {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
        }
        return 200, _jsonrpc_result(req_id, result), {"Mcp-Session-Id": session_id}

    if method == "ping":
        if is_notification:
            return 202, None, {}
        return 200, _jsonrpc_result(req_id, {}), {}

    if method == "tools/list":
        return 200, _jsonrpc_result(req_id, {"tools": MCP_TOOLS}), {}

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if not tool_name:
            return 200, _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name"), {}
        try:
            tool_result = call_mcp_tool(tool_name, arguments, ctx)
            mcp_result = {
                "content": [{"type": "text", "text": format_tool_result_text(tool_result)}],
                "structuredContent": tool_result,
                "isError": False,
            }
        except McpToolError as exc:
            err_payload = {"ok": False, "code": exc.code, "error": exc.message}
            mcp_result = {
                "content": [{"type": "text", "text": format_tool_result_text(err_payload)}],
                "structuredContent": err_payload,
                "isError": True,
            }
        return 200, _jsonrpc_result(req_id, mcp_result), {}

    if is_notification:
        return 202, None, {}
    return 200, _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), {}


def create_mcp_http_server(
    ctx: McpVaultContext,
    *,
    host: str = DEFAULT_MCP_HOST,
    port: int = DEFAULT_MCP_PORT,
    token: str | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing OneAM MCP over Streamable HTTP."""
    expected_token = (token or "").strip() or None
    if host not in _LOOPBACK_HOSTS and not expected_token:
        raise ValueError(
            "запуск MCP-сервера вне loopback (127.0.0.1/localhost/::1) без Bearer-токена запрещён; "
            "передайте --token или задайте ONEAM_MCP_TOKEN"
        )

    class _McpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(
            self,
            status: int,
            payload: Any,
            *,
            extra_headers: Mapping[str, str] | None = None,
            close: bool = False,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if close:
                self.close_connection = True
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_empty(self, status: int, *, extra_headers: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _check_auth(self) -> bool:
            if not expected_token:
                return True
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                self._send_json(401, {"ok": False, "error": "требуется заголовок Authorization: Bearer <token>"}, close=True)
                return False
            provided = auth[7:].strip()
            if not provided or not hmac.compare_digest(provided, expected_token):
                self._send_json(401, {"ok": False, "error": "неверный Bearer-токен"}, close=True)
                return False
            return True

        def _read_json_body(self) -> tuple[bool, Any]:
            raw_len = self.headers.get("Content-Length")
            try:
                content_len = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self._send_json(400, _jsonrpc_error(None, -32700, "Invalid Content-Length"), close=True)
                return False, None
            if content_len <= 0 or content_len > MAX_MCP_BODY_BYTES:
                self._send_json(
                    413 if content_len > MAX_MCP_BODY_BYTES else 400,
                    _jsonrpc_error(None, -32700, "Invalid body size"),
                    close=True,
                )
                return False, None
            raw = self.rfile.read(content_len)
            try:
                return True, json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, _jsonrpc_error(None, -32700, "Parse error: invalid JSON"))
                return False, None

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": SERVER_NAME,
                        "version": SERVER_VERSION,
                        "protocol": DEFAULT_PROTOCOL_VERSION,
                        "scope": "personal",
                        "tools": len(MCP_TOOLS),
                        "auth_required": bool(expected_token),
                    },
                )
                return
            if path in ("/mcp", "/"):
                if not self._check_auth():
                    return
                self._send_empty(405, extra_headers={"Allow": "POST, DELETE"})
                return
            self._send_json(404, {"ok": False, "error": "маршрут не найден"})

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path in ("/mcp", "/"):
                if not self._check_auth():
                    return
                self._send_empty(204)
                return
            self._send_json(404, {"ok": False, "error": "маршрут не найден"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path not in ("/mcp", "/"):
                self._send_json(404, {"ok": False, "error": "маршрут не найден"})
                return
            if not self._check_auth():
                return
            ok, payload = self._read_json_body()
            if not ok:
                return
            status, response, extra_headers = handle_jsonrpc_message(payload, ctx)
            if response is None:
                self._send_empty(status, extra_headers=extra_headers)
                return
            self._send_json(status, response, extra_headers=extra_headers)

    return ThreadingHTTPServer((host, port), _McpHandler)


def serve_mcp(
    ctx: McpVaultContext,
    *,
    host: str = DEFAULT_MCP_HOST,
    port: int = DEFAULT_MCP_PORT,
    token: str | None = None,
) -> None:
    server = create_mcp_http_server(ctx, host=host, port=port, token=token)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def check_remote_mcp_health(
    url: str,
    *,
    token: str | None = None,
    timeout_sec: float = DEFAULT_MCP_TIMEOUT_SEC,
) -> dict[str, Any]:
    base = url.rstrip("/")
    health_url = f"{base}/health"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(health_url, headers=headers, method="GET")
    try:
        with urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except HTTPError as exc:
        detail = sanitize_detail(exc.read().decode("utf-8", errors="replace"))
        return {"ok": False, "url": strip_url_credentials(base), "http_status": exc.code, "error": detail}
    except (URLError, OSError, ValueError) as exc:
        return {"ok": False, "url": strip_url_credentials(base), "error": sanitize_detail(str(exc))}

    return {
        "ok": bool(data.get("ok", True)),
        "url": strip_url_credentials(base),
        "health": data,
    }
