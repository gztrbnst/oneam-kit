"""MCP Streamable HTTP server (JSON-RPC 2.0 over stdlib ThreadingHTTPServer)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
import uuid

from bridge.http_transport import parse_env_file, sanitize_detail, strip_url_credentials

from .oauth import (
    DEFAULT_SCOPE,
    McpOAuthStore,
    append_query_params,
    build_authorization_server_metadata,
    build_protected_resource_metadata,
    render_authorize_html,
)
from .tools import MCP_TOOLS, McpToolError, McpVaultContext, call_mcp_tool, format_tool_result_text

DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 8767
DEFAULT_MCP_TIMEOUT_SEC = 10.0
MAX_MCP_BODY_BYTES = 262_144  # 256 KiB

SERVER_NAME = "oneam-mcp"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class McpServerConfig:
    host: str = DEFAULT_MCP_HOST
    port: int = DEFAULT_MCP_PORT
    token: str | None = None
    url: str = ""
    public_url: str = ""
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

    resolved_public_url = (
        env_map.get("ONEAM_MCP_PUBLIC_URL")
        or file_env.get("ONEAM_MCP_PUBLIC_URL")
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
        public_url=resolved_public_url,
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


_PROTECTED_RESOURCE_PATHS = frozenset({
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
})
_AUTH_SERVER_META_PATHS = frozenset({
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/mcp/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
    "/.well-known/openid-configuration/mcp",
    "/mcp/.well-known/openid-configuration",
})


def _extract_basic_auth(auth_header: str) -> tuple[str, str]:
    if not auth_header.startswith("Basic "):
        return "", ""
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        if ":" in decoded:
            cid, csec = decoded.split(":", 1)
            return cid, csec
    except Exception:
        pass
    return "", ""


def create_mcp_http_server(
    ctx: McpVaultContext,
    *,
    host: str = DEFAULT_MCP_HOST,
    port: int = DEFAULT_MCP_PORT,
    token: str | None = None,
    public_url: str = "",
    oauth_store: McpOAuthStore | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing OneAM MCP over Streamable HTTP with OAuth 2.1."""
    expected_token = (token or "").strip() or None
    if host not in _LOOPBACK_HOSTS and not expected_token:
        raise ValueError(
            "запуск MCP-сервера вне loopback (127.0.0.1/localhost/::1) без Bearer-токена запрещён; "
            "передайте --token или задайте ONEAM_MCP_TOKEN"
        )
    store = oauth_store if oauth_store is not None else McpOAuthStore()
    configured_public_url = (public_url or "").strip().rstrip("/")

    class _McpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _base_url(self) -> str:
            if configured_public_url:
                return configured_public_url
            proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
            if proto not in ("http", "https"):
                proto = "http"
            req_host = (
                self.headers.get("X-Forwarded-Host")
                or self.headers.get("Host")
                or f"{host}:{port}"
            ).split(",")[0].strip()
            return f"{proto}://{req_host}"

        def _cors_headers(self) -> dict[str, str]:
            return {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, Mcp-Protocol-Version, Mcp-Session-Id",
            }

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
            for k, v in self._cors_headers().items():
                self.send_header(k, v)
            if close:
                self.close_connection = True
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, status: int, body: str, *, close: bool = False) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            if close:
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_empty(self, status: int, *, extra_headers: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            for k, v in self._cors_headers().items():
                self.send_header(k, v)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _www_authenticate_header(self) -> str:
            base = self._base_url()
            return f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource", scope="{DEFAULT_SCOPE}"'

        def _check_auth(self) -> bool:
            if not expected_token:
                return True
            auth = self.headers.get("Authorization", "")
            www_auth = {"WWW-Authenticate": self._www_authenticate_header()}
            if not auth.startswith("Bearer "):
                self._send_json(
                    401,
                    {"ok": False, "error": "требуется заголовок Authorization: Bearer <token>"},
                    extra_headers=www_auth,
                    close=True,
                )
                return False
            provided = auth[7:].strip()
            if not provided:
                self._send_json(
                    401,
                    {"ok": False, "error": "неверный Bearer-токен"},
                    extra_headers=www_auth,
                    close=True,
                )
                return False
            if hmac.compare_digest(provided, expected_token) or store.is_valid_access_token(provided):
                return True
            self._send_json(
                401,
                {"ok": False, "error": "неверный Bearer-токен"},
                extra_headers=www_auth,
                close=True,
            )
            return False

        def _read_chunked_body(self) -> tuple[bool, bytes]:
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline(1024)
                if not size_line:
                    self._send_json(400, _jsonrpc_error(None, -32700, "Unexpected EOF in chunked body"), close=True)
                    return False, b""
                size_str = size_line.split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_str, 16)
                except ValueError:
                    self._send_json(400, _jsonrpc_error(None, -32700, "Invalid chunk size"), close=True)
                    return False, b""
                if chunk_size < 0:
                    self._send_json(400, _jsonrpc_error(None, -32700, "Negative chunk size"), close=True)
                    return False, b""
                if chunk_size == 0:
                    # Consume trailing headers up to empty CRLF line
                    while True:
                        trailer = self.rfile.readline(1024)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += chunk_size
                if total > MAX_MCP_BODY_BYTES:
                    self._send_json(413, _jsonrpc_error(None, -32700, "Invalid body size"), close=True)
                    return False, b""
                data = self.rfile.read(chunk_size)
                if len(data) != chunk_size:
                    self._send_json(400, _jsonrpc_error(None, -32700, "Truncated chunk"), close=True)
                    return False, b""
                chunks.append(data)
                crlf = self.rfile.readline(4)
                if crlf not in (b"\r\n", b"\n"):
                    self._send_json(400, _jsonrpc_error(None, -32700, "Missing chunk terminator"), close=True)
                    return False, b""
            body = b"".join(chunks)
            if not body:
                self._send_json(400, _jsonrpc_error(None, -32700, "Invalid body size"), close=True)
                return False, b""
            return True, body

        def _read_raw_body(self) -> tuple[bool, bytes]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                return self._read_chunked_body()
            raw_len = self.headers.get("Content-Length")
            try:
                content_len = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self._send_json(400, _jsonrpc_error(None, -32700, "Invalid Content-Length"), close=True)
                return False, b""
            if content_len <= 0 or content_len > MAX_MCP_BODY_BYTES:
                self._send_json(
                    413 if content_len > MAX_MCP_BODY_BYTES else 400,
                    _jsonrpc_error(None, -32700, "Invalid body size"),
                    close=True,
                )
                return False, b""
            return True, self.rfile.read(content_len)

        def _read_json_body(self) -> tuple[bool, Any]:
            ok, raw = self._read_raw_body()
            if not ok:
                return False, None
            try:
                return True, json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, _jsonrpc_error(None, -32700, "Parse error: invalid JSON"))
                return False, None

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._send_empty(204)

        def do_HEAD(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == "/health":
                self._send_empty(200)
                return
            if path in ("/mcp", "/"):
                if not self._check_auth():
                    return
                self._send_empty(200, extra_headers={"Allow": "POST, DELETE"})
                return
            self._send_empty(404)

        def _handle_oauth_authorize_get(self, query: str) -> None:
            params = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items() if v}
            ok, err, client_name = store.validate_authorize_request(
                response_type=params.get("response_type", ""),
                client_id=params.get("client_id", ""),
                redirect_uri=params.get("redirect_uri", ""),
                code_challenge=params.get("code_challenge", ""),
                code_challenge_method=params.get("code_challenge_method", ""),
            )
            if not ok:
                self._send_json(400, {"error": "invalid_request", "error_description": err})
                return
            hidden = {
                "response_type": params.get("response_type", "code"),
                "client_id": params.get("client_id", ""),
                "redirect_uri": params.get("redirect_uri", ""),
                "state": params.get("state", ""),
                "code_challenge": params.get("code_challenge", ""),
                "code_challenge_method": params.get("code_challenge_method", "S256"),
                "scope": params.get("scope", DEFAULT_SCOPE) or DEFAULT_SCOPE,
                "resource": params.get("resource", ""),
            }
            page = render_authorize_html(
                client_name=client_name,
                scope=hidden["scope"],
                hidden_fields=hidden,
            )
            self._send_html(200, page)

        def _handle_oauth_authorize_post(self) -> None:
            ok, raw = self._read_raw_body()
            if not ok:
                return
            form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True).items() if v}
            valid, err, client_name = store.validate_authorize_request(
                response_type=form.get("response_type", ""),
                client_id=form.get("client_id", ""),
                redirect_uri=form.get("redirect_uri", ""),
                code_challenge=form.get("code_challenge", ""),
                code_challenge_method=form.get("code_challenge_method", ""),
            )
            if not valid:
                self._send_json(400, {"error": "invalid_request", "error_description": err})
                return

            hidden = {
                "response_type": form.get("response_type", "code"),
                "client_id": form.get("client_id", ""),
                "redirect_uri": form.get("redirect_uri", ""),
                "state": form.get("state", ""),
                "code_challenge": form.get("code_challenge", ""),
                "code_challenge_method": form.get("code_challenge_method", "S256"),
                "scope": form.get("scope", DEFAULT_SCOPE) or DEFAULT_SCOPE,
                "resource": form.get("resource", ""),
            }
            provided_secret = (form.get("secret") or "").strip()
            if expected_token and not hmac.compare_digest(provided_secret, expected_token):
                page = render_authorize_html(
                    client_name=client_name,
                    scope=hidden["scope"],
                    hidden_fields=hidden,
                    error="Неверный ONEAM_MCP_TOKEN. Попробуйте ещё раз.",
                )
                self._send_html(403, page)
                return

            code = store.issue_authorization_code(
                client_id=hidden["client_id"],
                redirect_uri=hidden["redirect_uri"],
                code_challenge=hidden["code_challenge"],
                code_challenge_method=hidden["code_challenge_method"],
                scope=hidden["scope"],
                resource=hidden["resource"],
            )
            redir_params = {"code": code}
            if hidden["state"]:
                redir_params["state"] = hidden["state"]
            location = append_query_params(hidden["redirect_uri"], redir_params)
            self._send_empty(302, extra_headers={"Location": location, "Cache-Control": "no-store"})

        def _handle_oauth_register_post(self) -> None:
            ok, payload = self._read_json_body()
            if not ok:
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "invalid_client_metadata", "error_description": "JSON object expected"})
                return
            try:
                registered = store.register_client(payload)
            except ValueError as exc:
                self._send_json(400, {"error": "invalid_client_metadata", "error_description": str(exc)})
                return
            self._send_json(201, registered)

        def _handle_oauth_token_post(self) -> None:
            ok, raw = self._read_raw_body()
            if not ok:
                return
            ctype = (self.headers.get("Content-Type") or "").lower()
            params: dict[str, str] = {}
            if "application/json" in ctype:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        params = {str(k): str(v) for k, v in parsed.items() if v is not None}
                except (UnicodeDecodeError, ValueError):
                    self._send_json(400, {"error": "invalid_request", "error_description": "invalid JSON"})
                    return
            else:
                parsed_qs = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
                params = {k: v[0] for k, v in parsed_qs.items() if v}

            basic_cid, basic_secret = _extract_basic_auth(self.headers.get("Authorization", ""))
            client_id = params.get("client_id") or basic_cid
            client_secret = params.get("client_secret") or basic_secret or None
            grant_type = params.get("grant_type", "")

            if grant_type == "authorization_code":
                status, body = store.exchange_authorization_code(
                    code=params.get("code", ""),
                    redirect_uri=params.get("redirect_uri", ""),
                    client_id=client_id,
                    code_verifier=params.get("code_verifier", ""),
                    client_secret=client_secret,
                )
                self._send_json(status, body)
                return
            if grant_type == "refresh_token":
                status, body = store.refresh_access_token(
                    refresh_token=params.get("refresh_token", ""),
                    client_id=client_id,
                    client_secret=client_secret,
                )
                self._send_json(status, body)
                return
            self._send_json(400, {"error": "unsupported_grant_type", "error_description": f"unsupported grant_type: {grant_type}"})

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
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
                        "oauth_enabled": True,
                    },
                )
                return
            if path in _PROTECTED_RESOURCE_PATHS:
                self._send_json(200, build_protected_resource_metadata(self._base_url()))
                return
            if path in _AUTH_SERVER_META_PATHS:
                self._send_json(200, build_authorization_server_metadata(self._base_url()))
                return
            if path == "/oauth/authorize":
                self._handle_oauth_authorize_get(parsed.query)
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
            if path == "/oauth/register":
                self._handle_oauth_register_post()
                return
            if path == "/oauth/authorize":
                self._handle_oauth_authorize_post()
                return
            if path == "/oauth/token":
                self._handle_oauth_token_post()
                return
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
    public_url: str = "",
    oauth_store: McpOAuthStore | None = None,
) -> None:
    server = create_mcp_http_server(
        ctx,
        host=host,
        port=port,
        token=token,
        public_url=public_url,
        oauth_store=oauth_store,
    )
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
