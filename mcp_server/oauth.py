"""Built-in OAuth 2.1 + PKCE (S256) + RFC 7591/8414/9728 store for OneAM Remote MCP."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

DEFAULT_OAUTH_DB_REL = Path(".local/share/oneam/mcp-oauth.sqlite")
AUTH_CODE_TTL_SEC = 300          # 5 minutes
ACCESS_TOKEN_TTL_SEC = 2_592_000  # 30 days
REFRESH_TOKEN_TTL_SEC = 7_776_000  # 90 days
DEFAULT_SCOPE = "mcp"


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def is_valid_redirect_uri(uri: str) -> bool:
    """Allow https:// URIs and loopback http:// URIs per OAuth 2.1."""
    raw = (uri or "").strip()
    if not raw or len(raw) > 2048:
        return False
    parsed = urlsplit(raw)
    if parsed.fragment:
        return False
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and bool(host):
        return True
    if scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
        return True
    return False


def append_query_params(uri: str, params: dict[str, str]) -> str:
    parsed = urlsplit(uri)
    existing = parsed.query
    added = urlencode(params)
    new_query = f"{existing}&{added}" if existing else added
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, ""))


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    token_endpoint_auth_method: str
    client_secret_hash: str | None


class McpOAuthStore:
    """SQLite-backed OAuth 2.1 store (stores only SHA-256 hashes of secrets/tokens)."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or (Path.home() / DEFAULT_OAUTH_DB_REL)).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_secret_hash TEXT,
                    client_name TEXT NOT NULL,
                    redirect_uris_json TEXT NOT NULL,
                    token_endpoint_auth_method TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    code_challenge_method TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    token_hash TEXT PRIMARY KEY,
                    token_type TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def register_client(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_uris = payload.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris:
            raise ValueError("redirect_uris must be a non-empty list")
        redirect_uris: list[str] = []
        for item in raw_uris:
            if not isinstance(item, str) or not is_valid_redirect_uri(item):
                raise ValueError(f"invalid redirect_uri: {item!r}")
            redirect_uris.append(item.strip())

        client_name = str(payload.get("client_name") or "MCP Client").strip()[:120] or "MCP Client"
        auth_method = str(payload.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in {"none", "client_secret_post", "client_secret_basic"}:
            auth_method = "none"

        now = int(time.time())
        client_id = f"oneam_{secrets.token_urlsafe(18)}"
        client_secret: str | None = None
        client_secret_hash: str | None = None
        if auth_method != "none":
            client_secret = f"oneam_sec_{secrets.token_urlsafe(32)}"
            client_secret_hash = _sha256_hex(client_secret)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_clients
                    (client_id, client_secret_hash, client_name, redirect_uris_json, token_endpoint_auth_method, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, client_secret_hash, client_name, json.dumps(redirect_uris), auth_method, now),
            )

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": now,
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return resp

    def get_client(self, client_id: str) -> OAuthClient | None:
        if not client_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT client_id, client_secret_hash, client_name, redirect_uris_json, token_endpoint_auth_method "
                "FROM oauth_clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
        if not row:
            return None
        try:
            uris = tuple(str(u) for u in json.loads(row["redirect_uris_json"]))
        except (ValueError, TypeError):
            uris = ()
        return OAuthClient(
            client_id=str(row["client_id"]),
            client_name=str(row["client_name"]),
            redirect_uris=uris,
            token_endpoint_auth_method=str(row["token_endpoint_auth_method"]),
            client_secret_hash=str(row["client_secret_hash"]) if row["client_secret_hash"] else None,
        )

    def validate_authorize_request(
        self,
        *,
        response_type: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
    ) -> tuple[bool, str, str]:
        """Validate /oauth/authorize query params. Returns (ok, error_msg, display_client_name)."""
        if response_type != "code":
            return False, "unsupported_response_type: требуется response_type=code", ""
        if not client_id:
            return False, "invalid_request: требуется client_id", ""
        if not is_valid_redirect_uri(redirect_uri):
            return False, "invalid_request: недопустимый redirect_uri", ""
        if not code_challenge or len(code_challenge) < 32 or len(code_challenge) > 256:
            return False, "invalid_request: требуется PKCE code_challenge (S256)", ""
        if code_challenge_method != "S256":
            return False, "invalid_request: поддерживается только code_challenge_method=S256", ""

        client = self.get_client(client_id)
        if client is not None:
            if redirect_uri not in client.redirect_uris:
                return False, "invalid_request: redirect_uri не совпадает с зарегистрированным", ""
            return True, "", client.client_name
        # Allow pre-configured/URL-based client_id (CIMD) when redirect_uri is valid https/loopback
        return True, "", client_id[:80]

    def issue_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str = "S256",
        scope: str = DEFAULT_SCOPE,
        resource: str = "",
    ) -> str:
        code = f"oneam_code_{secrets.token_urlsafe(32)}"
        expires_at = int(time.time()) + AUTH_CODE_TTL_SEC
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_codes
                    (code_hash, client_id, redirect_uri, code_challenge, code_challenge_method, scope, resource, expires_at, used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    _sha256_hex(code),
                    client_id,
                    redirect_uri,
                    code_challenge,
                    code_challenge_method,
                    scope or DEFAULT_SCOPE,
                    resource,
                    expires_at,
                ),
            )
        return code

    def _verify_client_secret(self, client_id: str, client_secret: str | None) -> bool:
        client = self.get_client(client_id)
        if client is None or not client.client_secret_hash:
            return True
        if not client_secret:
            return False
        return hmac.compare_digest(_sha256_hex(client_secret), client.client_secret_hash)

    def _issue_token_pair(self, *, client_id: str, scope: str, resource: str) -> dict[str, Any]:
        now = int(time.time())
        access_token = f"oneam_at_{secrets.token_urlsafe(36)}"
        refresh_token = f"oneam_rt_{secrets.token_urlsafe(36)}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_tokens (token_hash, token_type, client_id, scope, resource, expires_at, created_at)
                VALUES (?, 'access', ?, ?, ?, ?, ?)
                """,
                (_sha256_hex(access_token), client_id, scope or DEFAULT_SCOPE, resource, now + ACCESS_TOKEN_TTL_SEC, now),
            )
            conn.execute(
                """
                INSERT INTO oauth_tokens (token_hash, token_type, client_id, scope, resource, expires_at, created_at)
                VALUES (?, 'refresh', ?, ?, ?, ?, ?)
                """,
                (_sha256_hex(refresh_token), client_id, scope or DEFAULT_SCOPE, resource, now + REFRESH_TOKEN_TTL_SEC, now),
            )
        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "refresh_token": refresh_token,
            "scope": scope or DEFAULT_SCOPE,
        }

    def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        client_id: str,
        code_verifier: str,
        client_secret: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not code or not code_verifier:
            return 400, {"error": "invalid_request", "error_description": "code and code_verifier are required"}
        code_hash = _sha256_hex(code)
        now = int(time.time())

        with self._connect() as conn:
            row = conn.execute(
                "SELECT code_hash, client_id, redirect_uri, code_challenge, code_challenge_method, scope, resource, expires_at, used "
                "FROM oauth_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if not row:
                return 400, {"error": "invalid_grant", "error_description": "invalid authorization code"}
            if int(row["used"]) != 0 or int(row["expires_at"]) < now:
                return 400, {"error": "invalid_grant", "error_description": "authorization code expired or already used"}

            expected_client_id = str(row["client_id"])
            if client_id and client_id != expected_client_id:
                return 400, {"error": "invalid_grant", "error_description": "client_id mismatch"}
            if redirect_uri and redirect_uri != str(row["redirect_uri"]):
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}
            if not self._verify_client_secret(expected_client_id, client_secret):
                return 401, {"error": "invalid_client", "error_description": "invalid client_secret"}

            try:
                computed = _pkce_s256(code_verifier)
            except UnicodeEncodeError:
                return 400, {"error": "invalid_grant", "error_description": "invalid code_verifier"}
            if not hmac.compare_digest(computed, str(row["code_challenge"])):
                return 400, {"error": "invalid_grant", "error_description": "PKCE verification failed"}

            conn.execute("UPDATE oauth_codes SET used = 1 WHERE code_hash = ?", (code_hash,))

        tokens = self._issue_token_pair(
            client_id=expected_client_id,
            scope=str(row["scope"]),
            resource=str(row["resource"]),
        )
        return 200, tokens

    def refresh_access_token(
        self,
        *,
        refresh_token: str,
        client_id: str = "",
        client_secret: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not refresh_token:
            return 400, {"error": "invalid_request", "error_description": "refresh_token is required"}
        token_hash = _sha256_hex(refresh_token)
        now = int(time.time())

        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_hash, client_id, scope, resource, expires_at "
                "FROM oauth_tokens WHERE token_hash = ? AND token_type = 'refresh'",
                (token_hash,),
            ).fetchone()
            if not row or int(row["expires_at"]) < now:
                return 400, {"error": "invalid_grant", "error_description": "invalid or expired refresh_token"}

            expected_client_id = str(row["client_id"])
            if client_id and client_id != expected_client_id:
                return 400, {"error": "invalid_grant", "error_description": "client_id mismatch"}
            if not self._verify_client_secret(expected_client_id, client_secret):
                return 401, {"error": "invalid_client", "error_description": "invalid client_secret"}

            conn.execute("DELETE FROM oauth_tokens WHERE token_hash = ?", (token_hash,))

        tokens = self._issue_token_pair(
            client_id=expected_client_id,
            scope=str(row["scope"]),
            resource=str(row["resource"]),
        )
        return 200, tokens

    def is_valid_access_token(self, token: str) -> bool:
        if not token:
            return False
        token_hash = _sha256_hex(token)
        now = int(time.time())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT expires_at FROM oauth_tokens WHERE token_hash = ? AND token_type = 'access'",
                (token_hash,),
            ).fetchone()
        return bool(row and int(row["expires_at"]) >= now)


def build_protected_resource_metadata(base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": [DEFAULT_SCOPE],
        "bearer_methods_supported": ["header"],
    }


def build_authorization_server_metadata(base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": [DEFAULT_SCOPE],
    }


def render_authorize_html(
    *,
    client_name: str,
    scope: str,
    hidden_fields: dict[str, str],
    error: str = "",
) -> str:
    esc_client = html.escape(client_name or "MCP Client")
    esc_scope = html.escape(scope or DEFAULT_SCOPE)
    error_block = (
        f'<div class="err">{html.escape(error)}</div>' if error else ""
    )
    hidden_html = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in hidden_fields.items()
    )
    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OneAM MCP — Авторизация</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f1115; color: #e6e8ec; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 16px; }}
  .card {{ background: #181c24; border: 1px solid #2a3140; border-radius: 12px; padding: 24px; max-width: 420px; width: 100%; box-shadow: 0 12px 32px rgba(0,0,0,0.4); }}
  h1 {{ font-size: 18px; margin: 0 0 8px; }}
  p {{ font-size: 14px; color: #aab2c0; line-height: 1.5; margin: 0 0 16px; }}
  .meta {{ background: #11141a; border: 1px solid #252b38; border-radius: 8px; padding: 10px 12px; font-size: 13px; margin-bottom: 16px; }}
  label {{ display: block; font-size: 13px; margin-bottom: 6px; color: #cbd2df; }}
  input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px; border: 1px solid #353e52; background: #0f1115; color: #fff; font-size: 14px; margin-bottom: 16px; }}
  button {{ width: 100%; padding: 11px; border: 0; border-radius: 8px; background: #3b82f6; color: #fff; font-size: 14px; font-weight: 600; cursor: pointer; }}
  button:hover {{ background: #2563eb; }}
  .err {{ background: #3b1820; border: 1px solid #7f1d1d; color: #fecaca; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px; }}
</style>
</head>
<body>
  <div class="card">
    <h1>OneAM Remote MCP</h1>
    <p>Клиент запрашивает доступ к вашему контуру <strong>personal/</strong> (handoffs, wiki, задачи, bridge).</p>
    <div class="meta">
      <div><strong>Клиент:</strong> {esc_client}</div>
      <div><strong>Scope:</strong> {esc_scope}</div>
    </div>
    {error_block}
    <form method="POST" action="/oauth/authorize">
      {hidden_html}
      <label for="secret">Токен доступа (ONEAM_MCP_TOKEN)</label>
      <input id="secret" name="secret" type="password" autocomplete="current-password" required autofocus placeholder="Вставьте ONEAM_MCP_TOKEN">
      <button type="submit">Разрешить доступ</button>
    </form>
  </div>
</body>
</html>
"""
