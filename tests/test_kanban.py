"""Tests for kanban module (config, PII gate, Vikunja provider, webhook->bridge, CLI)."""

from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.store import SessionBridge
from kanban import (
    KanbanConfig,
    KanbanError,
    PiiViolationError,
    VikunjaProvider,
    check_pii,
    extract_external_refs,
    format_report_markdown,
    handle_webhook_event,
    load_config,
    serve_webhook,
    verify_signature,
)


class _MockVikunjaState:
    def __init__(self, expected_token: str = "test-secret-token") -> None:
        self.expected_token = expected_token
        self.projects = [
            {"id": 1, "title": "Work", "identifier": "WRK", "description": "Work", "is_archived": False},
            {"id": 2, "title": "OneAM", "identifier": "OAM", "description": "Core", "is_archived": False},
        ]
        self.labels = [
            {"id": 10, "title": "backend", "hex_color": "3498db"},
        ]
        self.next_label_id = 11
        self.buckets = {
            1: [
                {"id": 101, "title": "Входящие"},
                {"id": 102, "title": "В работе"},
                {"id": 103, "title": "Ждёт человека"},
            ],
            2: [
                {"id": 201, "title": "Backlog"},
            ],
        }
        self.tasks: dict[int, dict] = {
            1001: {
                "id": 1001,
                "project_id": 1,
                "title": "Ticket #45678: исправить экспорт CSV (jira APP-901)",
                "description": "Связано с issue #77",
                "done": False,
                "priority": 2,
                "bucket_id": 102,
                "labels": [{"id": 10, "title": "backend"}],
                "created": "2026-12-01T10:00:00Z",
                "updated": "2026-12-10T12:00:00Z",
                "done_at": "0001-01-01T00:00:00Z",
            },
            1002: {
                "id": 1002,
                "project_id": 1,
                "title": "Закрытая задача jira APP-100",
                "description": "",
                "done": True,
                "priority": 1,
                "bucket_id": 102,
                "labels": [],
                "created": "2026-11-15T10:00:00Z",
                "updated": "2026-12-05T09:00:00Z",
                "done_at": "2026-12-05T09:00:00Z",
            },
        }
        self.next_task_id = 1003
        self.comments: dict[int, list[dict]] = {1001: []}
        self.next_comment_id = 500


def _start_mock_vikunja(state: _MockVikunjaState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _json(self, code: int, body) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            if auth != f"Bearer {state.expected_token}":
                self._json(401, {"message": "unauthorized"})
                return False
            return True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path == "/api/v1/info":
                self._json(200, {"version": "v2.8.0-mock"})
                return
            if not self._check_auth():
                return
            if path == "/api/v1/projects":
                self._json(200, state.projects)
                return
            if path == "/api/v1/labels":
                self._json(200, state.labels)
                return
            if path == "/api/v1/tasks/all":
                items = list(state.tasks.values())
                s = (qs.get("s") or [""])[0].casefold()
                if s:
                    items = [t for t in items if s in t["title"].casefold()]
                self._json(200, items)
                return
            parts = path.strip("/").split("/")
            # /api/v1/projects/{pid}/tasks
            if len(parts) == 5 and parts[2] == "projects" and parts[4] == "tasks":
                pid = int(parts[3])
                items = [t for t in state.tasks.values() if t["project_id"] == pid]
                s = (qs.get("s") or [""])[0].casefold()
                if s:
                    items = [t for t in items if s in t["title"].casefold()]
                self._json(200, items)
                return
            # /api/v1/projects/{pid}/views
            if len(parts) == 5 and parts[2] == "projects" and parts[4] == "views":
                pid = int(parts[3])
                self._json(200, [{"id": pid * 10, "view_kind": "kanban"}])
                return
            # /api/v1/projects/{pid}/views/{vid}/buckets
            if len(parts) == 7 and parts[2] == "projects" and parts[4] == "views" and parts[6] == "buckets":
                pid = int(parts[3])
                self._json(200, state.buckets.get(pid, []))
                return
            # /api/v1/tasks/{tid}
            if len(parts) == 4 and parts[2] == "tasks":
                tid = int(parts[3])
                task = state.tasks.get(tid)
                if not task:
                    self._json(404, {"message": "task not found"})
                    return
                self._json(200, task)
                return
            # /api/v1/tasks/{tid}/comments
            if len(parts) == 5 and parts[2] == "tasks" and parts[4] == "comments":
                tid = int(parts[3])
                self._json(200, state.comments.get(tid, []))
                return
            self._json(404, {"message": f"unknown GET {path}"})

        def do_PUT(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            path = urlsplit(self.path).path
            parts = path.strip("/").split("/")
            body = self._read_json()
            if path == "/api/v1/labels":
                lbl = {
                    "id": state.next_label_id,
                    "title": body["title"],
                    "hex_color": body.get("hex_color", ""),
                }
                state.next_label_id += 1
                state.labels.append(lbl)
                self._json(201, lbl)
                return
            if len(parts) == 5 and parts[2] == "projects" and parts[4] == "tasks":
                pid = int(parts[3])
                tid = state.next_task_id
                state.next_task_id += 1
                task = {
                    "id": tid,
                    "project_id": pid,
                    "title": body.get("title", ""),
                    "description": body.get("description", ""),
                    "done": False,
                    "priority": int(body.get("priority", 0)),
                    "bucket_id": 0,
                    "labels": [],
                    "created": "2026-12-11T00:00:00Z",
                    "updated": "2026-12-11T00:00:00Z",
                    "done_at": "0001-01-01T00:00:00Z",
                }
                state.tasks[tid] = task
                state.comments[tid] = []
                self._json(201, task)
                return
            if len(parts) == 5 and parts[2] == "tasks" and parts[4] == "labels":
                tid = int(parts[3])
                lid = int(body["label_id"])
                lbl = next((x for x in state.labels if x["id"] == lid), None)
                if not lbl or tid not in state.tasks:
                    self._json(404, {"message": "not found"})
                    return
                if not any(x["id"] == lid for x in state.tasks[tid]["labels"]):
                    state.tasks[tid]["labels"].append(lbl)
                self._json(201, {"label_id": lid})
                return
            if len(parts) == 5 and parts[2] == "tasks" and parts[4] == "comments":
                tid = int(parts[3])
                if tid not in state.tasks:
                    self._json(404, {"message": "task not found"})
                    return
                cid = state.next_comment_id
                state.next_comment_id += 1
                comment = {
                    "id": cid,
                    "comment": body.get("comment", ""),
                    "author": {"username": "agent"},
                    "created": "2026-12-11T01:00:00Z",
                }
                state.comments.setdefault(tid, []).append(comment)
                self._json(201, comment)
                return
            self._json(404, {"message": f"unknown PUT {path}"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            path = urlsplit(self.path).path
            parts = path.strip("/").split("/")
            body = self._read_json()
            if len(parts) == 4 and parts[2] == "tasks":
                tid = int(parts[3])
                if tid not in state.tasks:
                    self._json(404, {"message": "task not found"})
                    return
                state.tasks[tid].update(
                    {
                        k: v
                        for k, v in body.items()
                        if k in ("title", "description", "done", "priority", "project_id", "bucket_id", "due_date")
                    }
                )
                self._json(200, state.tasks[tid])
                return
            # /api/v1/projects/{pid}/views/{vid}/buckets/{bid}/tasks
            if len(parts) == 9 and parts[2] == "projects" and parts[6] == "buckets" and parts[8] == "tasks":
                tid = int(body["task_id"])
                bid = int(parts[7])
                if tid not in state.tasks:
                    self._json(404, {"message": "task not found"})
                    return
                state.tasks[tid]["bucket_id"] = bid
                self._json(200, {"task_id": tid, "bucket_id": bid})
                return
            self._json(404, {"message": f"unknown POST {path}"})

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            path = urlsplit(self.path).path
            parts = path.strip("/").split("/")
            # /api/v1/tasks/{tid}/labels/{lid}
            if len(parts) == 6 and parts[2] == "tasks" and parts[4] == "labels":
                tid = int(parts[3])
                lid = int(parts[5])
                if tid not in state.tasks:
                    self._json(404, {"message": "task not found"})
                    return
                state.tasks[tid]["labels"] = [x for x in state.tasks[tid]["labels"] if x["id"] != lid]
                self._json(200, {"message": "deleted"})
                return
            self._json(404, {"message": f"unknown DELETE {path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class TestKanbanConfigAndPii(unittest.TestCase):
    def test_config_precedence_cli_env_file_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config/oneam"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"kanban": {"url": "https://json.example", "default_project": "JSONProj"}}),
                encoding="utf-8",
            )
            (cfg_dir / "kanban.env").write_text(
                'ONEAM_KANBAN_URL="https://envfile.example"\nONEAM_KANBAN_TOKEN=tok-from-file\n',
                encoding="utf-8",
            )

            cfg = load_config(home=home, env={})
            self.assertEqual(cfg.base_url, "https://envfile.example")
            self.assertEqual(cfg.token, "tok-from-file")
            self.assertEqual(cfg.default_project, "JSONProj")

            cfg_env = load_config(home=home, env={"ONEAM_KANBAN_URL": "https://env.example"})
            self.assertEqual(cfg_env.base_url, "https://env.example")

            cfg_cli = load_config(
                home=home,
                env={"ONEAM_KANBAN_URL": "https://env.example"},
                base_url="https://cli.example/",
            )
            self.assertEqual(cfg_cli.base_url, "https://cli.example")

    def test_pii_gate_allows_depersonalized_refs(self) -> None:
        clean = "Проверить экспорт CSV по ticket #12345 и jira APP-420 (issue #99)"
        self.assertEqual(check_pii({"title": clean}), [])
        refs = extract_external_refs(clean)
        self.assertEqual(refs, {"jira": ["APP-420"], "ticket": ["12345"], "issue": ["99"]})

    def test_pii_gate_blocks_personal_data_and_secrets(self) -> None:
        cases = [
            ("email", "Написать user@example.org по задаче"),
            ("phone", "Позвонить +1 (555) 123-45-67"),
            ("bank-card", "Карта 4242 4242 4242 4242"),
            ("secret", "Токен tk_abcdefghijklmnopqrstuvwxyz1234"),
            ("secret", "Заголовок Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"),
        ]
        for expected_rule, sample in cases:
            with self.subTest(rule=expected_rule):
                findings = check_pii({"description": sample})
                rules = {f.rule for f in findings}
                self.assertIn(expected_rule, rules)
                for f in findings:
                    self.assertNotIn(sample, f.masked)

        # Non-Luhn 16-digit grouped number must not trigger bank-card false positive
        self.assertEqual(check_pii({"description": "ID 4276 1234 5678 9012"}), [])


class TestVikunjaProviderAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockVikunjaState()
        self.server, self.url = _start_mock_vikunja(self.state)
        self.config = KanbanConfig(base_url=self.url, token="test-secret-token", default_project="Work")
        self.provider = VikunjaProvider(self.config)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_health_projects_list_and_get(self) -> None:
        health = self.provider.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["version"], "v2.8.0-mock")

        projects = self.provider.list_projects()
        self.assertEqual([p.title for p in projects], ["Work", "OneAM"])

        open_tasks = self.provider.list_tasks("Work", done=False)
        self.assertEqual(len(open_tasks), 1)
        self.assertEqual(open_tasks[0].id, 1001)
        self.assertEqual(open_tasks[0].external_refs["jira"], ["APP-901"])
        self.assertEqual(open_tasks[0].external_refs["ticket"], ["45678"])

    def test_create_update_move_comment_needs_human_and_report(self) -> None:
        # PII must be blocked before hitting server
        with self.assertRaises(PiiViolationError):
            self.provider.create_task("Work", "Связаться с user@example.com")

        created = self.provider.create_task(
            "Work",
            "Ticket #99112: обновить парсер конфига (jira APP-999)",
            description="Без чувствительных данных",
            priority=3,
            labels=["backend", "urgent"],
            bucket="В работе",
        )
        self.assertEqual(created.bucket_id, 102)
        self.assertIn("urgent", created.labels)

        nh = self.provider.set_needs_human(
            created.id,
            active=True,
            comment="Уточнить формат ответа по ticket #99112",
            bucket="Ждёт человека",
        )
        self.assertEqual(nh.bucket_id, 103)
        self.assertIn("needs-human", nh.labels)

        comments = self.provider.list_comments(created.id)
        self.assertEqual(len(comments), 1)
        self.assertIn("99112", comments[0].text)

        report = self.provider.build_report("Work", since="2026-12-01")
        self.assertEqual(report["counts"]["needs_human"], 1)
        self.assertEqual(report["counts"]["done"], 1)
        md = format_report_markdown(report)
        self.assertIn("Ждёт человека", md)
        self.assertIn("APP-999", md)

        cleared = self.provider.set_needs_human(created.id, active=False)
        self.assertNotIn("needs-human", cleared.labels)

    def test_cli_end_to_end_and_pii_exit_code(self) -> None:
        env = dict(os.environ)
        env["ONEAM_KANBAN_URL"] = self.url
        env["ONEAM_KANBAN_TOKEN"] = "test-secret-token"

        res = subprocess.run(
            [sys.executable, str(REPO / "bin/oneam"), "kanban", "health", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(json.loads(res.stdout)["ok"])

        bad = subprocess.run(
            [
                sys.executable,
                str(REPO / "bin/oneam"),
                "kanban",
                "create",
                "--project",
                "Work",
                "--title",
                "Написать test@example.org",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        self.assertEqual(bad.returncode, 2)
        payload = json.loads(bad.stdout)
        self.assertEqual(payload["error"]["category"], "pii-blocked")

    def test_cli_multiline_text_files_and_utf8_bom_stdin(self) -> None:
        env = dict(os.environ)
        env["ONEAM_KANBAN_URL"] = self.url
        env["ONEAM_KANBAN_TOKEN"] = "test-secret-token"

        multiline_report = "Отчёт о выполнении (worker-dev, 2026-12-11):\n1. git pull — OK\n2. unittest — 93/93 OK\n"
        multiline_desc = "Строка 1: контекст\nСтрока 2: критерий готовности (jira APP-777)"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            report_file = tmp_dir / "report.md"
            desc_file = tmp_dir / "desc.md"
            nh_file = tmp_dir / "nh.md"
            # UTF-8 with BOM (as PowerShell Set-Content/Out-File often writes on Windows)
            report_file.write_bytes(b"\xef\xbb\xbf" + multiline_report.encode("utf-8"))
            desc_file.write_text(multiline_desc, encoding="utf-8")
            nh_file.write_text("Уточнение:\nстрока 2 по ticket #55555", encoding="utf-8")

            # 1. create --description-file
            created = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin/oneam"),
                    "kanban",
                    "create",
                    "--project",
                    "Work",
                    "--title",
                    "Многострочная задача",
                    "--description-file",
                    str(desc_file),
                    "--json",
                ],
                capture_output=True,
                text=True,
            encoding="utf-8",
            errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            created_task = json.loads(created.stdout)["task"]
            self.assertEqual(created_task["description"], multiline_desc)
            task_id = str(created_task["id"])

            # 2. comment --text-file (with UTF-8 BOM and multiple lines)
            c_file = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin/oneam"),
                    "kanban",
                    "comment",
                    task_id,
                    "--text-file",
                    str(report_file),
                    "--json",
                ],
                capture_output=True,
                text=True,
            encoding="utf-8",
            errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(c_file.returncode, 0, c_file.stderr)
            c_file_text = json.loads(c_file.stdout)["comment"]["text"]
            self.assertEqual(c_file_text, multiline_report.strip())
            self.assertFalse(c_file_text.startswith("\ufeff"))

            # 3. comment --text - (UTF-8 BOM via stdin)
            c_stdin = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin/oneam"),
                    "kanban",
                    "comment",
                    task_id,
                    "--text",
                    "-",
                    "--json",
                ],
                input=b"\xef\xbb\xbf" + multiline_report.encode("utf-8"),
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(c_stdin.returncode, 0, c_stdin.stderr.decode("utf-8", errors="replace"))
            c_stdin_text = json.loads(c_stdin.stdout.decode("utf-8"))["comment"]["text"]
            self.assertEqual(c_stdin_text, multiline_report.strip())

            # 4. needs-human --comment-file
            nh_res = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin/oneam"),
                    "kanban",
                    "needs-human",
                    task_id,
                    "--comment-file",
                    str(nh_file),
                    "--json",
                ],
                capture_output=True,
                text=True,
            encoding="utf-8",
            errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(nh_res.returncode, 0, nh_res.stderr)
            comments = self.provider.list_comments(int(task_id))
            self.assertEqual(comments[-1].text, "Уточнение:\nстрока 2 по ticket #55555")

            # 5. conflict between --text and --text-file -> validation error
            conflict = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin/oneam"),
                    "kanban",
                    "comment",
                    task_id,
                    "--text",
                    "inline",
                    "--text-file",
                    str(report_file),
                    "--json",
                ],
                capture_output=True,
                text=True,
            encoding="utf-8",
            errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(conflict.returncode, 1)
            self.assertEqual(json.loads(conflict.stdout)["error"]["category"], "validation")

            # 6. check-text --text-file
            pii_ok = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin/oneam"),
                    "kanban",
                    "check-text",
                    "--text-file",
                    str(report_file),
                    "--json",
                ],
                capture_output=True,
                text=True,
            encoding="utf-8",
            errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(pii_ok.returncode, 0, pii_ok.stderr)
            self.assertTrue(json.loads(pii_ok.stdout)["clean"])


class TestKanbanWebhookToBridge(unittest.TestCase):
    def test_webhook_event_enqueues_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = SessionBridge(db_path=Path(tmp) / "bridge.db")
            bridge.register_session("worker-dev", harness="codex", workspace="/tmp")

            payload = {
                "event_name": "task.comment.created",
                "time": "2026-12-11T03:00:00Z",
                "data": {
                    "task": {
                        "id": 42,
                        "title": "Ticket #12345: уточнение формата ответа",
                        "description": "Ответственный [agent:worker-dev]",
                        "labels": [{"id": 1, "title": "needs-human"}],
                    },
                    "comment": {"id": 77, "comment": "Используй JSON v2"},
                    "doer": {"username": "owner"},
                },
            }

            first = handle_webhook_event(payload, bridge)
            self.assertEqual(first["action"], "enqueued")
            self.assertEqual(first["recipient"], "worker-dev")

            second = handle_webhook_event(payload, bridge)
            self.assertEqual(second["action"], "duplicate")

            offered = bridge.offer(recipient="worker-dev")
            self.assertEqual(len(offered), 1)
            self.assertIn("Используй JSON v2", offered[0]["message"])

    def test_webhook_http_server_verifies_hmac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bridge.db"
            secret = "top-secret-webhook"
            server = serve_webhook(host="127.0.0.1", port=0, db_path=db_path, secret=secret)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                host, port = server.server_address
                body = json.dumps(
                    {
                        "event_name": "task.updated",
                        "time": "2026-12-11T03:05:00Z",
                        "data": {
                            "task": {
                                "id": 55,
                                "title": "Задача #55 [agent:coordinator]",
                                "done": False,
                                "updated": "2026-12-11T03:05:00Z",
                            },
                            "doer": {"username": "owner"},
                        },
                    }
                ).encode("utf-8")
                sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

                self.assertTrue(verify_signature(body, sig, secret))
                self.assertFalse(verify_signature(body, "deadbeef", secret))
                self.assertFalse(verify_signature(body, sig, None))
                self.assertFalse(verify_signature(body, sig, ""))
                self.assertFalse(verify_signature(body, None, secret))

                req = Request(
                    f"http://{host}:{port}/webhook",
                    data=body,
                    headers={"Content-Type": "application/json", "X-Vikunja-Signature": sig},
                    method="POST",
                )
                with urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    result = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(result["action"], "enqueued")
            finally:
                server.shutdown()
                server.server_close()

    def test_webhook_rejects_non_loopback_without_secret_and_bad_task_id(self) -> None:
        from kanban.config import KanbanError

        with self.assertRaises(KanbanError):
            serve_webhook(host="0.0.0.0", port=0, secret=None)

        with tempfile.TemporaryDirectory() as tmp:
            bridge = SessionBridge(db_path=Path(tmp) / "bridge.db")
            with self.assertRaises(KanbanError):
                handle_webhook_event(
                    {"event_name": "task.updated", "data": {"task": {"id": "not-a-number"}}},
                    bridge,
                )

    def test_webhook_filter_modes_and_ttl(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmp:
            bridge = SessionBridge(db_path=Path(tmp) / "bridge.db")
            fixed_now = datetime(2026, 12, 13, 0, 0, 0, tzinfo=timezone.utc)

            plain_created = {
                "event_name": "task.created",
                "time": "2026-12-13T00:00:00Z",
                "data": {"task": {"id": 101, "title": "Импорт задачи без тега"}},
            }
            res_ignored = handle_webhook_event(plain_created, bridge, default_recipient="hub-node", now=fixed_now)
            self.assertEqual(res_ignored["action"], "ignored")
            self.assertEqual(bridge.offer("hub-node"), [])

            nh_updated = {
                "event_name": "task.updated",
                "time": "2026-12-13T00:01:00Z",
                "data": {
                    "task": {
                        "id": 102,
                        "title": "Нужен человек",
                        "labels": [{"title": "needs-human"}],
                        "updated": "2026-12-13T00:01:00Z",
                    }
                },
            }
            res_nh = handle_webhook_event(nh_updated, bridge, default_recipient="hub-node", ttl_sec=3600, now=fixed_now)
            self.assertEqual(res_nh["action"], "enqueued")
            self.assertEqual(res_nh["recipient"], "hub-node")
            self.assertEqual(res_nh["expires_at"], "2026-12-13T01:00:00Z")
            self.assertIsNotNone(res_nh["message"]["expires"])

            comment_ev = {
                "event_name": "task.comment.created",
                "time": "2026-12-13T00:02:00Z",
                "data": {
                    "task": {"id": 103, "title": "Комментарий"},
                    "comment": {"id": 9, "comment": "Проверь пожалуйста"},
                },
            }
            res_strict = handle_webhook_event(
                comment_ev, bridge, default_recipient="hub-node", filter_mode="strict", now=fixed_now
            )
            self.assertEqual(res_strict["action"], "ignored")

            res_targeted = handle_webhook_event(
                comment_ev, bridge, default_recipient="hub-node", filter_mode="targeted", now=fixed_now
            )
            self.assertEqual(res_targeted["action"], "enqueued")

            res_all = handle_webhook_event(
                plain_created, bridge, default_recipient="hub-node", filter_mode="all", ttl_sec=0, now=fixed_now
            )
            self.assertEqual(res_all["action"], "enqueued")
            self.assertIsNone(res_all["expires_at"])
            self.assertIsNone(res_all["message"]["expires"])


if __name__ == "__main__":
    unittest.main()
