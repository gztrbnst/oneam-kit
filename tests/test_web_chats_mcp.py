"""Tests for #12: Push handoff adapter, Remote MCP server, and sanitized Google Drive mirror."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bridge.store import SessionBridge
from handoff_auto.adapters.push import PushInboxAdapter, submit_handoff_delta
from handoff_auto.core import run_auto_handoff
from kanban.provider import KanbanTask
from mcp_server.http_server import create_mcp_http_server
from mcp_server.tools import McpToolError, McpVaultContext, call_mcp_tool
from sync_mirror.gdrive import build_sanitized_mirror, sync_to_gdrive


class _FakeKanbanProvider:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.listed: list[dict] = []

    def list_tasks(
        self,
        project_ref=None,
        *,
        label=None,
        done=None,
        search=None,
        limit=50,
    ):
        self.listed.append(
            {
                "project_ref": project_ref,
                "label": label,
                "done": done,
                "search": search,
                "limit": limit,
            }
        )
        return [
            KanbanTask(
                id=42,
                project_id=1,
                title="Проверить токен Bearer supersecret_token_1234567890 и email user@example.com",
                priority=2,
                labels=("feature",),
            )
        ]

    def create_task(
        self,
        project_ref,
        title,
        *,
        description="",
        priority=0,
        labels=None,
        due_date=None,
        bucket=None,
    ):
        self.created.append(
            {
                "title": title,
                "project": project_ref,
                "description": description,
                "priority": priority,
                "labels": list(labels or []),
                "due_date": due_date,
                "bucket": bucket,
            }
        )
        return KanbanTask(
            id=101,
            project_id=1,
            title=title,
            description=description,
            priority=priority,
            labels=tuple(labels or ()),
        )


_FAKE_GH_TOKEN = "ghp_" + "1234567890abcdefghij123456"
_FAKE_OPENAI_KEY = "sk-" + "proj-abcdef123456789012345678"
_FAKE_ANTHROPIC_KEY = "sk-" + "ant-1234567890abcdefghij"


def _create_test_vault(root: Path) -> Path:
    vault = root / "vault"
    (vault / "personal/handoffs").mkdir(parents=True)
    (vault / "personal/wiki/demo").mkdir(parents=True)
    (vault / "work/handoffs").mkdir(parents=True)
    (vault / "work/wiki").mkdir(parents=True)

    (vault / "personal/index.md").write_text(
        "# Карта OneAM\nКонтакт: alice@example.com\nПроект: demo\n",
        encoding="utf-8",
    )
    (vault / "personal/handoffs/demo.md").write_text(
        f"# Handoff: demo\n\n## Состояние сейчас\nКлюч: {_FAKE_GH_TOKEN}\nВсё работает.\n",
        encoding="utf-8",
    )
    (vault / "personal/wiki/demo/arch.md").write_text(
        "# Архитектура Demo\n\nMCP-сервер работает поверх HTTP.\nТелефон: +7 999 123-45-67\n",
        encoding="utf-8",
    )
    (vault / "work/handoffs/secret.md").write_text("# Work secret\nТолько для работы.\n", encoding="utf-8")
    (vault / "work/wiki/internal.md").write_text("# Internal 1C\nНе должно утечь.\n", encoding="utf-8")
    return vault


class PushInboxAdapterTests(unittest.TestCase):
    def test_submit_and_merge_via_auto_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            vault = _create_test_vault(base)
            cfg_dir = home / ".config/oneam"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"root": str(vault), "default_scope": "personal"}),
                encoding="utf-8",
            )
            inbox = base / "inbox"

            res = submit_handoff_delta(
                project="demo",
                source="chatgpt-web",
                summary=f"Обсудили API с client@example.com и токеном {_FAKE_OPENAI_KEY}",
                decisions=["Маскируем PII везде"],
                next_step=["Поднять MCP-сервер"],
                inbox_dir=inbox,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["redacted"])
            saved_text = Path(res["path"]).read_text(encoding="utf-8")
            self.assertNotIn("client@example.com", saved_text)
            self.assertNotIn(_FAKE_OPENAI_KEY, saved_text)
            self.assertIn("[REDACTED]", saved_text)

            adapter = PushInboxAdapter(home=home, inbox_dir=inbox)
            sessions = adapter.list_idle_sessions(idle_minutes=30)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].extra["project_slug"], "demo")

            digest = adapter.extract_digest(sessions[0])
            self.assertIn("chatgpt-web", digest)
            self.assertIn("Маскируем PII везде", digest)

            generated_calls: list[str] = []

            def _fake_gen(slug, old_handoff, dig, max_bytes, latest_activity):
                generated_calls.append(dig)
                return (
                    f"# Handoff: {slug}\n\n"
                    "## Дата/ветка\n- 2026-12-14\n\n"
                    "## Состояние сейчас\n- Обновлено из push-дельты.\n\n"
                    "## Принятые решения\n- Маскируем PII везде.\n\n"
                    "## В работе\n- Готово.\n\n"
                    "## Ограничения/нельзя\n- Нет.\n\n"
                    "## Следующий шаг\n- Проверить handoff.\n"
                )

            report = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                adapter_names=["push"],
                home=home,
                env={"ONEAM_HANDOFF_INBOX_DIR": str(inbox)},
                generator=_fake_gen,
            )
            self.assertFalse(report.errors)
            self.assertEqual(report.handed_off, 1)
            self.assertEqual(report.archived, 1)
            self.assertEqual(len(generated_calls), 1)
            self.assertFalse(Path(res["path"]).exists())
            processed = list((inbox / "processed/demo").glob("*.json"))
            self.assertEqual(len(processed), 1)
            self.assertIn("Обновлено из push-дельты", (vault / "personal/handoffs/demo.md").read_text(encoding="utf-8"))


class McpToolsAndHttpTests(unittest.TestCase):
    def test_tools_mask_pii_and_enforce_personal_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = _create_test_vault(base)
            fake_kanban = _FakeKanbanProvider()
            ctx = McpVaultContext.from_environment(
                home=base,
                vault_root=vault,
                inbox_dir=base / "inbox",
                bridge_db=base / "bridge.sqlite",
                env={},
                kanban_factory=lambda: fake_kanban,
            )

            # 1. get_context masks handoff, index, and kanban tasks
            context = call_mcp_tool("oneam_get_context", {"project": "demo"}, ctx)
            self.assertTrue(context["handoff_found"])
            self.assertNotIn("kanban_warning", context)
            self.assertEqual(fake_kanban.listed[0]["project_ref"], "demo")
            self.assertIs(fake_kanban.listed[0]["done"], False)
            self.assertEqual(fake_kanban.listed[0]["limit"], 20)
            self.assertNotIn(_FAKE_GH_TOKEN, context["handoff"])
            self.assertNotIn("alice@example.com", context["index"])
            self.assertNotIn("user@example.com", context["open_tasks"][0]["title"])
            self.assertNotIn("supersecret_token_1234567890", context["open_tasks"][0]["title"])
            self.assertIn("[REDACTED]", context["handoff"])

            # 2. read_wiki masks phone and blocks traversal to work/
            wiki = call_mcp_tool("oneam_read_wiki", {"path": "demo/arch.md"}, ctx)
            self.assertIn("MCP-сервер", wiki["content"])
            self.assertNotIn("+7 999 123-45-67", wiki["content"])
            self.assertIn("[REDACTED]", wiki["content"])

            with self.assertRaises(McpToolError) as err_ctx:
                call_mcp_tool("oneam_read_wiki", {"path": "../../work/wiki/internal.md"}, ctx)
            self.assertEqual(err_ctx.exception.code, "path-forbidden")

            # 3. search_wiki searches only personal/
            search = call_mcp_tool("oneam_search_wiki", {"query": "Internal 1C"}, ctx)
            self.assertEqual(search["total_matches"], 0)
            search_ok = call_mcp_tool("oneam_search_wiki", {"query": "MCP-сервер"}, ctx)
            self.assertEqual(search_ok["total_matches"], 1)
            self.assertNotIn("+7 999 123-45-67", search_ok["results"][0]["snippet"])

            # 4. create_task masks PII before forwarding to kanban
            created = call_mcp_tool(
                "oneam_create_task",
                {
                    "title": "Позвонить клиенту +7 912 345-67-89",
                    "description": "Почта bob@example.com",
                    "project": "OneAM",
                },
                ctx,
            )
            self.assertTrue(created["ok"])
            self.assertEqual(fake_kanban.created[0]["project"], "OneAM")
            self.assertNotIn("+7 912 345-67-89", fake_kanban.created[0]["title"])
            self.assertNotIn("bob@example.com", fake_kanban.created[0]["description"])

            # 5. bridge_send masks PII and enqueues in SQLite
            sent = call_mcp_tool(
                "oneam_bridge_send",
                {
                    "to": "rig",
                    "summary": "Задача для rig",
                    "message": f"Проверь ключ {_FAKE_ANTHROPIC_KEY}",
                },
                ctx,
            )
            self.assertTrue(sent["ok"])
            bridge = SessionBridge(base / "bridge.sqlite")
            offered = bridge.offer("rig")
            self.assertEqual(len(offered), 1)
            self.assertNotIn(_FAKE_ANTHROPIC_KEY, offered[0]["message"])
            self.assertIn("[REDACTED]", offered[0]["message"])

    def test_http_server_auth_and_jsonrpc_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = _create_test_vault(base)
            ctx = McpVaultContext.from_environment(
                home=base,
                vault_root=vault,
                inbox_dir=base / "inbox",
                bridge_db=base / "bridge.sqlite",
                env={},
                kanban_factory=lambda: _FakeKanbanProvider(),
            )

            # Binding outside loopback without token must fail
            with self.assertRaises(ValueError):
                create_mcp_http_server(ctx, host="0.0.0.0", port=0, token=None)

            token = "test-mcp-bearer-secret"
            from mcp_server.oauth import McpOAuthStore
            server = create_mcp_http_server(
                ctx,
                host="127.0.0.1",
                port=0,
                token=token,
                oauth_store=McpOAuthStore(base / "oauth.sqlite"),
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"

                # /health is open
                with urlopen(f"{base_url}/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])
                    self.assertEqual(health["scope"], "personal")

                # /mcp without token -> 401
                req_no_auth = Request(
                    f"{base_url}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as http_err:
                    urlopen(req_no_auth, timeout=5)
                self.assertEqual(http_err.exception.code, 401)
                http_err.exception.close()

                def _rpc(payload: dict):
                    req = Request(
                        f"{base_url}/mcp",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {token}",
                        },
                        method="POST",
                    )
                    with urlopen(req, timeout=5) as resp:
                        raw = resp.read().decode("utf-8")
                        return resp.status, dict(resp.headers), (json.loads(raw) if raw else None)

                # initialize
                status, headers, body = _rpc(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
                )
                self.assertEqual(status, 200)
                self.assertIn("Mcp-Session-Id", headers)
                self.assertEqual(body["result"]["protocolVersion"], "2025-03-26")

                # notifications/initialized -> 202
                status, _, body = _rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
                self.assertEqual(status, 202)
                self.assertIsNone(body)

                # tools/list
                status, _, body = _rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                self.assertEqual(status, 200)
                tool_names = {t["name"] for t in body["result"]["tools"]}
                self.assertIn("oneam_get_context", tool_names)
                self.assertIn("oneam_submit_handoff_delta", tool_names)
                self.assertIn("oneam_bridge_send", tool_names)
                self.assertIn("oneam_bridge_inbox", tool_names)
                self.assertIn("oneam_bridge_ack", tool_names)
                self.assertIn("oneam_bridge_verify", tool_names)

                # tools/call
                status, _, body = _rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "oneam_submit_handoff_delta",
                            "arguments": {
                                "project": "demo",
                                "source": "gemini-web",
                                "summary": "Итог веб-сессии для test@example.com",
                                "next_step": ["Проверить деплой"],
                            },
                        },
                    }
                )
                self.assertEqual(status, 200)
                self.assertFalse(body["result"]["isError"])
                structured = body["result"]["structuredContent"]
                self.assertTrue(structured["ok"])
                self.assertEqual(structured["source"], "gemini-web")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_mcp_oauth21_pkce_full_flow(self) -> None:
        import base64
        import hashlib
        from urllib.parse import parse_qs, urlencode, urlsplit
        from urllib.request import HTTPRedirectHandler, build_opener
        from mcp_server.oauth import McpOAuthStore

        class _NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = _create_test_vault(base)
            ctx = McpVaultContext(
                home=base,
                vault_root=vault,
                personal_dir=vault / "personal",
                inbox_dir=base / "inbox",
                bridge_db=base / "bridge.sqlite",
                env={},
                kanban_factory=lambda: _FakeKanbanProvider(),
            )
            secret_token = "owner-secret-token-for-oauth"
            server = create_mcp_http_server(
                ctx,
                host="127.0.0.1",
                port=0,
                token=secret_token,
                public_url="https://mcp.example.test",
                oauth_store=McpOAuthStore(base / "oauth.sqlite"),
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"

                # 1. 401 includes WWW-Authenticate pointing to resource_metadata
                req_401 = Request(
                    f"{base_url}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as err:
                    urlopen(req_401, timeout=5)
                self.assertEqual(err.exception.code, 401)
                www_auth = err.exception.headers.get("WWW-Authenticate", "")
                self.assertIn("https://mcp.example.test/.well-known/oauth-protected-resource", www_auth)
                err.exception.close()

                # 2. Protected resource & authorization server discovery (including /mcp variants)
                for path in (
                    "/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-protected-resource/mcp",
                ):
                    with urlopen(f"{base_url}{path}", timeout=5) as resp:
                        meta = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(meta["resource"], "https://mcp.example.test/mcp")
                        self.assertEqual(meta["authorization_servers"], ["https://mcp.example.test"])

                for path in (
                    "/.well-known/oauth-authorization-server",
                    "/.well-known/oauth-authorization-server/mcp",
                    "/mcp/.well-known/oauth-authorization-server",
                    "/.well-known/openid-configuration/mcp",
                ):
                    with urlopen(f"{base_url}{path}", timeout=5) as resp:
                        as_meta = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(as_meta["issuer"], "https://mcp.example.test")
                        self.assertEqual(as_meta["authorization_endpoint"], "https://mcp.example.test/oauth/authorize")
                        self.assertEqual(as_meta["token_endpoint"], "https://mcp.example.test/oauth/token")
                        self.assertEqual(as_meta["registration_endpoint"], "https://mcp.example.test/oauth/register")
                        self.assertIn("S256", as_meta["code_challenge_methods_supported"])

                # 3. Dynamic Client Registration (RFC 7591)
                redirect_uri = "https://gemini.google.com/oauth/callback"
                reg_req = Request(
                    f"{base_url}/oauth/register",
                    data=json.dumps({
                        "client_name": "Gemini Web",
                        "redirect_uris": [redirect_uri],
                        "token_endpoint_auth_method": "none",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(reg_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 201)
                    reg = json.loads(resp.read().decode("utf-8"))
                client_id = reg["client_id"]

                # 4. PKCE S256 challenge + GET /oauth/authorize
                verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk-extra-entropy-1234"
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                auth_params = {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "state": "st-42",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "mcp",
                }
                with urlopen(f"{base_url}/oauth/authorize?{urlencode(auth_params)}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html_page = resp.read().decode("utf-8")
                    self.assertIn("Gemini Web", html_page)

                # 5. Wrong owner secret -> 403
                no_redir = build_opener(_NoRedirect)
                bad_form = urlencode({**auth_params, "secret": "wrong-secret"}).encode("utf-8")
                with self.assertRaises(HTTPError) as err:
                    no_redir.open(Request(f"{base_url}/oauth/authorize", data=bad_form, headers={"Content-Type": "application/x-www-form-urlencoded"}))
                self.assertEqual(err.exception.code, 403)
                err.exception.close()

                # 6. Correct owner secret -> 302 with code & state
                ok_form = urlencode({**auth_params, "secret": secret_token}).encode("utf-8")
                with self.assertRaises(HTTPError) as redir:
                    no_redir.open(Request(f"{base_url}/oauth/authorize", data=ok_form, headers={"Content-Type": "application/x-www-form-urlencoded"}))
                self.assertEqual(redir.exception.code, 302)
                location = redir.exception.headers.get("Location", "")
                redir.exception.close()
                qs = parse_qs(urlsplit(location).query)
                self.assertEqual(qs["state"][0], "st-42")
                auth_code = qs["code"][0]

                # 7. Wrong PKCE verifier -> 400
                bad_tok = urlencode({
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                    "code_verifier": "wrong-verifier",
                }).encode("utf-8")
                with self.assertRaises(HTTPError) as err:
                    urlopen(Request(f"{base_url}/oauth/token", data=bad_tok, headers={"Content-Type": "application/x-www-form-urlencoded"}))
                self.assertEqual(err.exception.code, 400)
                err.exception.close()

                # 8. Valid PKCE exchange -> access_token + refresh_token
                tok_form = urlencode({
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                    "code_verifier": verifier,
                }).encode("utf-8")
                with urlopen(Request(f"{base_url}/oauth/token", data=tok_form, headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    tok = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(tok["token_type"], "Bearer")
                access_token = tok["access_token"]
                refresh_token = tok["refresh_token"]

                # 9. Call /mcp with OAuth access_token
                mcp_req = Request(
                    f"{base_url}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/list"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {access_token}"},
                    method="POST",
                )
                with urlopen(mcp_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    tools_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(tools_body["result"]["tools"]), 9)

                # 10. Refresh token rotation
                ref_form = urlencode({
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                }).encode("utf-8")
                with urlopen(Request(f"{base_url}/oauth/token", data=ref_form, headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    ref_tok = json.loads(resp.read().decode("utf-8"))
                self.assertNotEqual(ref_tok["access_token"], access_token)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


class SanitizedGdriveMirrorTests(unittest.TestCase):
    def test_build_sanitized_mirror_and_sync_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = _create_test_vault(base)
            staging = base / "staging"
            (staging / "stale.md").parent.mkdir(parents=True, exist_ok=True)
            (staging / "stale.md").write_text("old", encoding="utf-8")

            report = build_sanitized_mirror(vault, staging, include_all_wiki=True)
            self.assertTrue(report["ok"])
            self.assertEqual(report["files_total"], 3)
            self.assertEqual(report["redacted_count"], 3)
            self.assertFalse((staging / "stale.md").exists())
            self.assertFalse((staging / "work").exists())

            mirrored_handoff = (staging / "handoffs/demo.md").read_text(encoding="utf-8")
            self.assertNotIn(_FAKE_GH_TOKEN, mirrored_handoff)
            self.assertIn("[REDACTED]", mirrored_handoff)

            with self.assertRaises(ValueError):
                build_sanitized_mirror(vault, staging, wiki_paths=["../../work/wiki/internal.md"])

            captured_cmd: list[str] = []

            def _fake_runner(cmd):
                captured_cmd.extend(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="dry-run ok", stderr="")

            sync_res = sync_to_gdrive(
                remote="gdrive:OneAM-Mirror",
                vault_root=vault,
                staging_dir=staging,
                include_all_wiki=True,
                dry_run=True,
                runner=_fake_runner,
            )
            self.assertTrue(sync_res["ok"])
            self.assertEqual(sync_res["mode"], "dry-run")
            self.assertEqual(captured_cmd[0], "rclone")
            self.assertEqual(captured_cmd[1], "sync")
            self.assertEqual(captured_cmd[3], "gdrive:OneAM-Mirror")
            self.assertIn("--dry-run", captured_cmd)

    def test_mcp_bridge_structured_send_inbox_ack_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vault = _create_test_vault(base)
            ctx = McpVaultContext(
                home=base,
                vault_root=vault,
                personal_dir=vault / "personal",
                inbox_dir=base / "inbox",
                bridge_db=base / "bridge.sqlite",
                env={},
                kanban_factory=lambda: _FakeKanbanProvider(),
            )

            # 1. Structured handoff from gemini -> rig with secret redaction and topic
            sent = call_mcp_tool(
                "oneam_bridge_send",
                {
                    "to": "rig",
                    "sender": "gemini-web",
                    "title": "Проверка маршрутизации",
                    "topic": "rig-routing",
                    "verified_facts": [f"Конфиг проверен (token={_FAKE_GH_TOKEN})"],
                    "hypotheses_to_verify": ["Порт 8767 слушает только loopback"],
                    "rejected_options": ["Открывать 0.0.0.0 без токена"],
                    "requested_action": "Проверить ss -ltnp и отчитаться",
                    "done_criteria": ["Подтверждён 127.0.0.1:8767"],
                },
                ctx,
            )
            self.assertTrue(sent["ok"])
            self.assertEqual(sent["topic"], "rig-routing")
            self.assertEqual(sent["revision"], 1)
            msg_id = sent["id"]

            # 2. Recipient `rig` pulls inbox via mode=offer
            inbox = call_mcp_tool(
                "oneam_bridge_inbox",
                {"recipient": "rig", "mode": "offer", "limit": 5},
                ctx,
            )
            self.assertTrue(inbox["ok"])
            self.assertEqual(inbox["count"], 1)
            pulled = inbox["messages"][0]
            self.assertEqual(pulled["id"], msg_id)
            self.assertEqual(pulled["state"], "offered")
            self.assertIn("## Verified Facts", pulled["message"])
            self.assertIn("## Requested Action", pulled["message"])
            self.assertNotIn(_FAKE_GH_TOKEN, pulled["message"])
            self.assertIn("[REDACTED]", pulled["message"])

            # 3. Verify & auto-ack + send report back to gemini-web
            verified = call_mcp_tool(
                "oneam_bridge_verify",
                {
                    "message_id": msg_id,
                    "recipient": "rig",
                    "status": "verified",
                    "confirmed_facts": ["127.0.0.1:8767 подтверждён 2026-12-14 UTC"],
                    "refuted_claims": [],
                    "open_questions": ["Нужен ли backup-туннель?"],
                    "gdrive_url": "https://docs.google.com/document/d/demo-doc",
                },
                ctx,
            )
            self.assertTrue(verified["ok"])
            self.assertTrue(verified["acked"])
            self.assertEqual(verified["verification_status"], "verified")
            self.assertIsNotNone(verified["reply_sent"])
            self.assertEqual(verified["reply_sent"]["to"], "gemini-web")

            # 4. gemini-web reads verification reply and explicitly acks it
            reply_inbox = call_mcp_tool(
                "oneam_bridge_inbox",
                {"recipient": "gemini-web", "mode": "offer"},
                ctx,
            )
            self.assertEqual(reply_inbox["count"], 1)
            reply_msg = reply_inbox["messages"][0]
            self.assertIn("127.0.0.1:8767 подтверждён", reply_msg["message"])
            self.assertIn("https://docs.google.com/document/d/demo-doc", reply_msg["message"])

            acked = call_mcp_tool(
                "oneam_bridge_ack",
                {"recipient": "gemini-web", "message_id": reply_msg["id"], "notes": "принято в чат"},
                ctx,
            )
            self.assertTrue(acked["ok"])
            self.assertEqual(acked["state"], "delivered-to-context")

    def test_mcp_fleet_roster_alias_and_unknown_recipient_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            (root / "personal/handoffs").mkdir(parents=True)
            (root / "personal/wiki/ecosystem").mkdir(parents=True)
            (root / "personal/handoffs/oneam.md").write_text("# Handoff: oneam\nOK\n", encoding="utf-8")
            (root / "personal/wiki/ecosystem/fleet-roster.md").write_text(
                "# Ростер флота\n"
                "| agent_id | Роль |\n"
                "| --- | --- |\n"
                f"| `rig` | штаб secret {_FAKE_GH_TOKEN} |\n"
                "| `roster-only-bot` | динамический участник |\n",
                encoding="utf-8",
            )
            cfg_dir = Path(tmp) / ".config/oneam"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"known_agents": ["cfg-custom-bot"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            ctx = McpVaultContext.from_environment(
                home=Path(tmp),
                vault_root=root,
                bridge_db=Path(tmp) / "bridge.sqlite",
            )

            ctx_res = call_mcp_tool("oneam_get_context", {"project": "oneam", "include_tasks": False}, ctx)
            self.assertIn("fleet_roster", ctx_res)
            self.assertIn("Ростер флота", ctx_res["fleet_roster"])
            self.assertNotIn(_FAKE_GH_TOKEN, ctx_res["fleet_roster"])

            no_roster = call_mcp_tool(
                "oneam_get_context",
                {"project": "oneam", "include_tasks": False, "include_roster": False},
                ctx,
            )
            self.assertNotIn("fleet_roster", no_roster)

            alias_sent = call_mcp_tool(
                "oneam_bridge_send",
                {"to": "agy", "sender": "gemini", "message": "Через алиас"},
                ctx,
            )
            self.assertEqual(alias_sent["recipient"], "rig")
            self.assertEqual(alias_sent["alias_resolved_from"], "agy")
            self.assertNotIn("recipient_warning", alias_sent)

            for known_id in ("cfg-custom-bot", "roster-only-bot"):
                sent = call_mcp_tool(
                    "oneam_bridge_send",
                    {"to": known_id, "sender": "rig", "message": f"Привет {known_id}"},
                    ctx,
                )
                self.assertEqual(sent["recipient"], known_id)
                self.assertNotIn("recipient_warning", sent)

            unknown_sent = call_mcp_tool(
                "oneam_bridge_send",
                {"to": "unknown-bot", "sender": "gemini", "message": "Неизвестному"},
                ctx,
            )
            self.assertEqual(unknown_sent["recipient"], "unknown-bot")
            self.assertIn("recipient_warning", unknown_sent)


if __name__ == "__main__":
    unittest.main()
