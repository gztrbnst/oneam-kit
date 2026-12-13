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

    def list_tasks(self, project=None, include_done=False):
        return [
            KanbanTask(
                id=42,
                project_id=1,
                title="Проверить токен Bearer supersecret_token_1234567890 и email user@example.com",
                priority=2,
                labels=("feature",),
            )
        ]

    def create_task(self, *, title, project=None, description="", priority=0, labels=None):
        self.created.append(
            {
                "title": title,
                "project": project,
                "description": description,
                "priority": priority,
                "labels": list(labels or []),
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
    (vault / "work/wiki/internal.md").write_text("# Internal Work\nНе должно утечь.\n", encoding="utf-8")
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
                return f"# Handoff: {slug}\n\n## Состояние сейчас\nОбновлено из push-дельты.\n"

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
            search = call_mcp_tool("oneam_search_wiki", {"query": "Internal Work"}, ctx)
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
            self.assertNotIn("+7 912 345-67-89", fake_kanban.created[0]["title"])
            self.assertNotIn("bob@example.com", fake_kanban.created[0]["description"])

            # 5. bridge_send masks PII and enqueues in SQLite
            sent = call_mcp_tool(
                "oneam_bridge_send",
                {
                    "to": "hub-node",
                    "summary": "Задача для hub-node",
                    "message": f"Проверь ключ {_FAKE_ANTHROPIC_KEY}",
                },
                ctx,
            )
            self.assertTrue(sent["ok"])
            bridge = SessionBridge(base / "bridge.sqlite")
            offered = bridge.offer("hub-node")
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
            server = create_mcp_http_server(ctx, host="127.0.0.1", port=0, token=token)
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


if __name__ == "__main__":
    unittest.main()
