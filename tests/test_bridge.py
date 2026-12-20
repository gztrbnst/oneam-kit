from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.ext_adapter import pull_from_oneam_bridge, push_to_oneam_bridge
from bridge.http_transport import (
    BridgeRemoteConfig,
    RemoteSessionBridge,
    load_remote_config,
    serve_bridge,
)
from bridge.store import BridgeError, SessionBridge, format_delivery_context, wake_body


class SessionBridgeUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "session-bridge.sqlite"
        self.bridge = SessionBridge(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_register_and_list_sessions_with_ttl(self):
        self.bridge.register_session("dev-1", harness="codex", role="dev", workspace="/work/a", ttl_sec=60, now=1000)
        self.bridge.register_session("coord-1", harness="agy", role="hq", workspace="/work/hq", ttl_sec=10, now=1000)

        live_at_5s = self.bridge.list_sessions(now=6000)
        self.assertEqual({s["session_id"] for s in live_at_5s}, {"dev-1", "coord-1"})

        live_at_20s = self.bridge.list_sessions(now=21000)
        self.assertEqual([s["session_id"] for s in live_at_20s], ["dev-1"])

        all_at_20s = self.bridge.list_sessions(include_stale=True, now=21000)
        statuses = {s["session_id"]: s["status"] for s in all_at_20s}
        self.assertEqual(statuses, {"dev-1": "live", "coord-1": "stale"})

    def test_idempotency_and_payload_conflict(self):
        first = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Собрать пакет",
            idempotency_key="k1",
            now=1000,
        )
        self.assertFalse(first["duplicate"])
        dup = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Собрать пакет",
            idempotency_key="k1",
            now=2000,
        )
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["id"], first["id"])

        with self.assertRaises(BridgeError):
            self.bridge.enqueue(
                sender="coord-1",
                recipient="dev-1",
                message="Другой текст",
                idempotency_key="k1",
                now=3000,
            )

    def test_revisions_supersedes_and_older_revision(self):
        v1 = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Версия 1",
            topic="T-1",
            revision=1,
            now=1000,
        )
        v2 = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Версия 2",
            topic="T-1",
            revision=2,
            supersedes=v1["id"],
            now=2000,
        )
        self.assertEqual(v2["state"], "queued")

        older = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Поздняя старая ревизия",
            topic="T-1",
            revision=1,
            idempotency_key="late-v1",
            now=3000,
        )
        # Revision 1 already exists for this topic -> rejected if same revision, so test revision 3 then late 2
        self.assertEqual(older["state"], "superseded")

    def test_revisions_offer_delivers_only_latest(self):
        v1 = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Старый план",
            topic="plan",
            revision=1,
            now=1000,
        )
        v2 = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Новый план",
            topic="plan",
            revision=2,
            supersedes=v1["id"],
            now=2000,
        )
        offered = self.bridge.offer("dev-1", now=3000)
        self.assertEqual(len(offered), 1)
        self.assertEqual(offered[0]["id"], v2["id"])
        self.assertEqual(offered[0]["message"], "Новый план")

    def test_ttl_expiration_for_status_and_task(self):
        self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Временный статус",
            kind="status",
            expires_at="2026-12-11T10:00:00Z",
            now=1_796_983_100_000,
        )
        self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="Срочная задача",
            kind="task",
            expires_at="2026-12-11T10:00:00Z",
            now=1_796_983_100_000,
        )
        after_expiry = 1_796_983_300_000
        offered = self.bridge.offer("dev-1", now=after_expiry)
        self.assertEqual(len(offered), 1)
        self.assertEqual(offered[0]["kind"], "task")
        self.assertIn("Срок поручения истёк", offered[0]["message"])

        with self.assertRaises(BridgeError):
            self.bridge.enqueue(
                sender="coord-1",
                recipient="dev-1",
                message="STOP с TTL запрещён",
                kind="stop",
                expires_at="2026-12-11T10:00:00Z",
            )

    def test_sticky_stop_and_explicit_cancel_by_original_sender(self):
        stop = self.bridge.enqueue(
            sender="coord-1",
            recipient="dev-1",
            message="STOP: не пушить",
            kind="stop",
            topic="deploy",
            revision=1,
            now=1000,
        )
        self.assertEqual(len(self.bridge.active_stops("dev-1")), 1)

        with self.assertRaises(BridgeError):
            self.bridge.enqueue(
                sender="coord-1",
                recipient="dev-1",
                message="Продолжаем",
                kind="task",
                topic="deploy",
                revision=2,
                now=2000,
            )

        with self.assertRaises(BridgeError):
            self.bridge.cancel("other-actor", stop["id"], "чужая отмена", now=3000)

        offered = self.bridge.offer("dev-1", now=3000)
        self.assertEqual(offered[0]["id"], stop["id"])

        cancelled = self.bridge.cancel("coord-1", stop["id"], "разрешено человеком", now=4000)
        self.assertFalse(cancelled["active_stop"])
        self.assertEqual(self.bridge.active_stops("dev-1"), [])

        # Because STOP was already offered, a control constraint message must be queued
        follow_up = self.bridge.offer("dev-1", now=5000)
        self.assertEqual(len(follow_up), 1)
        self.assertEqual(follow_up[0]["kind"], "constraint")
        self.assertIn("разрешено человеком", follow_up[0]["message"])

    def test_offer_retry_after_60s_and_ack_clears_body(self):
        msg = self.bridge.enqueue(sender="coord-1", recipient="dev-1", message="Секретная задача", now=1000)
        first_offer = self.bridge.offer("dev-1", now=2000)
        self.assertEqual(len(first_offer), 1)
        self.assertIn("BRIDGE-CONTEXT:", format_delivery_context(first_offer))

        # Before 60s -> not re-offered
        self.assertEqual(self.bridge.offer("dev-1", now=30_000), [])

        # After 60s -> re-offered with same ID
        retry_offer = self.bridge.offer("dev-1", now=65_000)
        self.assertEqual([m["id"] for m in retry_offer], [msg["id"]])

        acked = self.bridge.acknowledge("dev-1", msg["id"], evidence={"source": "unit-test"}, now=66_000)
        self.assertEqual(acked["state"], "delivered-to-context")

        conn = sqlite3.connect(str(self.db_path))
        try:
            body_val = conn.execute("SELECT body FROM messages WHERE id=?", (msg["id"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertIsNone(body_val)

    def test_wake_lifecycle(self):
        # Status message does not reserve wake
        self.bridge.enqueue(sender="coord-1", recipient="dev-1", message="ping", kind="status", now=1000)
        self.assertIsNone(self.bridge.reserve_wake("dev-1", now=1100))

        self.bridge.enqueue(sender="coord-1", recipient="dev-1", message="task", kind="task", now=1200)
        token = self.bridge.reserve_wake("dev-1", now=1300)
        self.assertIsNotNone(token)
        # Coalesced while reserved
        self.assertIsNone(self.bridge.reserve_wake("dev-1", now=1400))

        self.bridge.finish_wake("dev-1", token, transport="command", native_id="n-1", now=1500)
        self.assertTrue(self.bridge.observe_wake("dev-1", wake_body(token, "coord-1")))

    def test_oneam_bridge_pull_idempotent_and_push(self):
        handoffs = [
            {
                "id": "h-101",
                "title": "Проверить сборку",
                "summary": "Убедиться что сервис жив",
                "direction": "external_to_local",
                "requested_action": "Проверить /models",
                "done_criteria": "HTTP 200",
            }
        ]

        def fake_list_runner(cmd):
            self.assertIn("list", cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"handoffs": handoffs}), stderr="")

        first = pull_from_oneam_bridge(self.bridge, recipient="coord-1", direction="external_to_local", runner=fake_list_runner, binary="oneam-bridge")
        self.assertEqual(first["imported"], 1)
        self.assertEqual(first["duplicates"], 0)

        second = pull_from_oneam_bridge(self.bridge, recipient="coord-1", direction="external_to_local", runner=fake_list_runner, binary="oneam-bridge")
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["duplicates"], 1)

        def fake_push_runner(cmd):
            self.assertIn("push", cmd)
            self.assertIn("local_to_worker", cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": "h-202"}), stderr="")

        pushed = push_to_oneam_bridge(
            direction="local_to_worker",
            title="Готово",
            summary="Проверено",
            runner=fake_push_runner,
            binary="oneam-bridge",
        )
        self.assertTrue(pushed["ok"])
        self.assertEqual(pushed["result"]["id"], "h-202")

    def test_schema_user_version_and_future_version_guard(self):
        from bridge.store import SCHEMA_VERSION

        self.bridge.register_session("ver-1", harness="codex", role="dev", now=1000)
        conn = sqlite3.connect(str(self.db_path))
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, SCHEMA_VERSION)
            # Simulate legacy DB with user_version=0 and existing data
            conn.execute("PRAGMA user_version = 0")
            conn.commit()
        finally:
            conn.close()

        sessions = self.bridge.list_sessions(now=1500)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "ver-1")

        conn = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(BridgeError):
            self.bridge.list_sessions(now=1600)

    def test_offer_sender_limit_bypasses_hol_and_cancel_bulk(self):
        for i in range(25):
            self.bridge.enqueue(
                sender="kanban-webhook",
                recipient="hub-node",
                message=f"Webhook #{i}",
                summary=f"WH {i}",
                idempotency_key=f"wh-{i}",
                now=1000 + i,
            )
        worker_msg = self.bridge.enqueue(
            sender="worker-node",
            recipient="hub-node",
            message="Reply from worker-node",
            summary="Reply",
            idempotency_key="worker-reply-1",
            now=2000,
        )

        only_worker = self.bridge.offer("hub-node", sender="worker-node", limit=5, now=3000)
        self.assertEqual([m["id"] for m in only_worker], [worker_msg["id"]])

        limited = self.bridge.offer("hub-node", sender="kanban-webhook", limit=3, now=3000)
        self.assertEqual(len(limited), 3)

        bulk = self.bridge.cancel_bulk(sender="kanban-webhook", recipient="hub-node", reason="cleanup spam", now=4000)
        self.assertTrue(bulk["ok"])
        self.assertEqual(bulk["cancelled_count"], 25)

        self.assertEqual(self.bridge.offer("hub-node", sender="kanban-webhook", now=5000), [])
        worker_status = self.bridge.status("worker-node", message_id=worker_msg["id"], now=5000)
        self.assertEqual(worker_status[0]["state"], "offered")

    def test_offer_budget_counts_utf8_bytes(self):
        cyrillic_body = "Проверка12"  # 8 cyrillic (16 bytes) + 2 ascii (2 bytes) = 18 bytes
        msg = self.bridge.enqueue(sender="coord-1", recipient="dev-1", message=cyrillic_body, now=1000)
        self.assertEqual(len(cyrillic_body), 10)
        self.assertEqual(len(cyrillic_body.encode("utf-8")), 18)

        self.assertEqual(self.bridge.offer("dev-1", budget=15, now=2000), [])

        offered = self.bridge.offer("dev-1", budget=18, now=2000)
        self.assertEqual([m["id"] for m in offered], [msg["id"]])


class SessionBridgeCliTests(unittest.TestCase):
    def test_multiline_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "queue.sqlite"
            path = root / "report with spaces.txt"
            env = dict(os.environ, ONEAM_SESSION_ID="writer", PYTHONUTF8="1")
            cmd = [sys.executable, str(REPO / "bin/oneam")]
            if os.name == "nt":
                # Exercise a batch launcher without putting the message in argv.
                launcher = root / "oneam.cmd"
                launcher.write_bytes(b'@"%TEST_PYTHON%" "%TEST_CLI%" %*\r\n')
                env.update(TEST_PYTHON=cmd[0], TEST_CLI=cmd[1])
                cmd = [str(launcher)]
            for newline in ("\n", "\r\n"):
                body = newline.join(['  Отчёт "A&B"', "", "+ строка", "END  ", ""]).encode()
                path.write_bytes(b"\xef\xbb\xbf" + body)
                for source in (["--message-file", str(path)], ["--stdin"], ["--message-file", "-"]):
                    result = subprocess.run(
                        [*cmd, "bridge", "send", "--db", str(db), "--to", "reader",
                         "--message-sha256", hashlib.sha256(body).hexdigest().upper(), *source, "--json"],
                        env=env, input=body, capture_output=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, (result.stderr, result.stdout))
                    with closing(sqlite3.connect(db)) as conn:
                        stored = conn.execute("SELECT body FROM messages WHERE id=?",
                                              (json.loads(result.stdout)["id"],)).fetchone()[0]
                    self.assertEqual(stored.encode(), body)

    def test_invalid_input_never_enqueued(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "queue.sqlite"
            for args, data in [
                ([], b""), (["--stdin", "--message", "x"], b"x"),
                (["--message-file", str(db)], b""), (["--stdin"], b" \r\n"),
                (["--stdin"], b"bad\xff"), (["--stdin"], b"x" * 12001),
                (["--stdin"], b"x" * 50000),
                (["--message-sha256", hashlib.sha256(b"a\nb").hexdigest(), "--message", "a"], b""),
            ]:
                result = subprocess.run(
                    [sys.executable, str(REPO / "bin/oneam"), "bridge", "send",
                     "--db", str(db), "--to", "reader", "--json", *args],
                    env=dict(os.environ, ONEAM_SESSION_ID="writer", PYTHONUTF8="1"),
                    input=data, capture_output=True, timeout=30,
                )
                self.assertNotEqual(result.returncode, 0, args)
                self.assertNotIn(b"Traceback", result.stderr)
                self.assertFalse(db.exists())

    def test_cli_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "bridge.sqlite"
            env = {**os.environ, "ONEAM_SESSION_ID": "coord-cli"}

            def run_cli(*args):
                return subprocess.run(
                    [sys.executable, str(REPO / "bin/oneam"), "bridge", *args, "--db", str(db), "--json"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    check=False,
                )

            reg = run_cli("register", "--session", "dev-cli", "--harness", "opencode", "--role", "dev")
            self.assertEqual(reg.returncode, 0, reg.stderr)

            sent = run_cli("send", "--to", "dev-cli", "--message", "Выполнить тесты", "--summary", "Тесты")
            self.assertEqual(sent.returncode, 0, sent.stderr)
            msg_id = json.loads(sent.stdout)["id"]

            offered = run_cli("offer", "--to", "dev-cli")
            self.assertEqual(offered.returncode, 0, offered.stderr)
            self.assertEqual(len(json.loads(offered.stdout)["messages"]), 1)

            acked = run_cli("ack", "--to", "dev-cli", "--id", msg_id)
            self.assertEqual(acked.returncode, 0, acked.stderr)
            self.assertEqual(json.loads(acked.stdout)["state"], "delivered-to-context")

            for i in range(4):
                s = run_cli("send", "--to", "dev-cli", "--message", f"Noise {i}", "--summary", f"N{i}")
                self.assertEqual(s.returncode, 0, s.stderr)
            limited_offer = run_cli("offer", "--to", "dev-cli", "--from", "coord-cli", "--limit", "2")
            self.assertEqual(limited_offer.returncode, 0, limited_offer.stderr)
            self.assertEqual(len(json.loads(limited_offer.stdout)["messages"]), 2)

            bulk_res = run_cli("cancel", "--sender", "coord-cli", "--to", "dev-cli", "--reason", "cleanup")
            self.assertEqual(bulk_res.returncode, 0, bulk_res.stderr)
            self.assertEqual(json.loads(bulk_res.stdout)["cancelled_count"], 4)


class SessionBridgeHttpTests(unittest.TestCase):
    def test_cli_stdin_http_exact_limit(self):
        body = ("😀" * 11995 + "\r\nEND").encode()
        result = subprocess.run(
            [sys.executable, str(REPO / "bin/oneam"), "bridge", "send",
             "--url", self.url, "--token", self.token, "--to", "reader", "--stdin", "--json"],
            env=dict(os.environ, ONEAM_SESSION_ID="writer", PYTHONUTF8="1"),
            input=body, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, (result.stderr, result.stdout))
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT body FROM messages").fetchone()[0].encode(), body)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "bridge-http.sqlite"
        self.token = "test-secret-token-42"
        self.server = serve_bridge(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            token=self.token,
        )
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        import threading

        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def snapshot_lines(self, remote):
        env = {"ONEAM_BRIDGE_DB": str(self.db_path),
               "ONEAM_BRIDGE_URL": self.url if remote else "",
               "ONEAM_BRIDGE_TOKEN": self.token}
        with patch.dict(os.environ, env), patch.object(Path, "home", return_value=Path(self.tmp.name)):
            snapshot = runpy.run_path(str(REPO / "bin/hq-snapshot"))
            return list(snapshot["snapshot"](Path(self.tmp.name), "work", Path(self.tmp.name),
                                             [], 0, True, agent_id="worker"))

    def test_snapshot_history_and_limits(self):
        local = SessionBridge(db_path=self.db_path)
        def send(**kwargs):
            return local.enqueue(sender="sender", recipient="worker", message="task", **kwargs)

        first = send(topic="old")
        for count in range(1, 201):
            local.cancel("sender", send(idempotency_key=str(count))["id"], "test")
            if count >= 199:
                for remote in (False, True):
                    with self.subTest(count=count, remote=remote):
                        lines = self.snapshot_lines(remote)
                        self.assertIn("- Pending (worker): 1", lines)
                        self.assertTrue(any(first["id"][:8] in line and "old" in line for line in lines))
        send(kind="stop")
        send(kind="status", expires_at="2000-01-01T00:00:00Z", now=1)
        send(expires_at="2000-01-01T00:00:00Z", now=1)
        for index in range(19):
            send(idempotency_key=f"live-{index}", now=1)

        def delivery_states():
            conn = sqlite3.connect(self.db_path)
            try:
                return conn.execute("SELECT id, state, body FROM messages ORDER BY seq").fetchall()
            finally:
                conn.close()

        before = delivery_states()
        for remote in (False, True):
            lines = self.snapshot_lines(remote)
            self.assertIn("- Pending (worker): 22 · active STOP: 1", lines)
            items = [line for line in lines if "sender->worker" in line]
            self.assertEqual(len(items), 20)
            self.assertIn("[STOP]", items[0])
            self.assertTrue(any("needs-review" in line for line in items))
            self.assertEqual(delivery_states(), before)
        for index in range(179):
            send(idempotency_key=f"extra-{index}")
            if index >= 177:
                for remote in (False, True):
                    self.assertIn("- Pending (worker): 200+ · active STOP: 1", self.snapshot_lines(remote))

    def test_snapshot_legacy_http(self):
        with patch.object(RemoteSessionBridge, "_request", side_effect=[
            {"messages": []}, {"messages": [], "has_more": False}, {"stops": []},
        ]):
            output = "\n".join(self.snapshot_lines(True))
            self.assertIn("DEGRADED", output)
            self.assertIn("Pending (worker): unknown", output)

    def test_snapshot_config_without_url(self):
        config = Path(self.tmp.name) / ".config/oneam/config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('{"hq_snapshot_loopback": true}', encoding="utf-8")
        env = {"ONEAM_BRIDGE_URL": "", "ONEAM_BRIDGE_DB": "", "ONEAM_BRIDGE_TOKEN": self.token}
        with patch.dict(os.environ, env), patch.object(Path, "home", return_value=Path(self.tmp.name)), \
                patch("bridge.http_transport.DEFAULT_HTTP_PORT", self.port):
            snapshot = runpy.run_path(str(REPO / "bin/hq-snapshot"))
            self.assertEqual(list(snapshot["pending_lines"]("worker")), ["- Pending (worker): 0"])

    def test_snapshot_error_isolated(self):
        for method in ("status", "active_stops"):
            with patch.object(SessionBridge, method, side_effect=sqlite3.OperationalError("private")):
                output = "\n".join(self.snapshot_lines(False))
                self.assertIn("ERROR (oneam-bridge SQLite)", output)
                self.assertIn("## Projects", output)
                self.assertNotIn("private", output)
                self.assertNotIn("Pending (", output)
        self.server.shutdown()
        self.server.server_close()
        output = "\n".join(self.snapshot_lines(True))
        self.assertIn("ERROR (oneam-bridge HTTP)", output)
        self.assertIn("## Projects", output)
        self.assertNotIn("Pending (", output)

    def test_non_loopback_requires_token(self):
        with self.assertRaises(BridgeError):
            serve_bridge(host="0.0.0.0", port=0, db_path=self.db_path, token=None)

    def test_shared_token_cannot_monitor_all_recipients(self):
        client = RemoteSessionBridge(url=self.url, token=self.token)
        with self.assertRaisesRegex(BridgeError, "403"):
            client.monitor()

    def test_shared_token_cannot_manage_wakes(self):
        client = RemoteSessionBridge(url=self.url, token=self.token)
        with self.assertRaisesRegex(BridgeError, "403"):
            client.reserve_wake("worker")

    def test_auth_rejects_missing_or_wrong_token(self):
        unauth = RemoteSessionBridge(url=self.url, token=None)
        self.assertTrue(unauth.health()["ok"])
        with self.assertRaises(BridgeError) as ctx:
            unauth.list_sessions()
        self.assertIn("401", str(ctx.exception))

        wrong = RemoteSessionBridge(url=self.url, token="wrong-token-value")
        with self.assertRaises(BridgeError) as ctx2:
            wrong.list_sessions()
        self.assertIn("401", str(ctx2.exception))
        self.assertNotIn("wrong-token-value", str(ctx2.exception))

    def test_remote_roundtrip_and_cli_over_http(self):
        client = RemoteSessionBridge(url=self.url, token=self.token)
        self.assertTrue(client.health()["ok"])

        reg = client.register_session("worker-node", harness="codex", role="worker", workspace="/tmp/ws")
        self.assertEqual(reg["session_id"], "worker-node")
        sessions = client.list_sessions()
        self.assertEqual([s["session_id"] for s in sessions], ["worker-node"])

        # Hub (local SQLite) sends to remote spoke
        local = SessionBridge(db_path=self.db_path)
        sent = local.enqueue(
            sender="hub-node",
            recipient="worker-node",
            message="Проверить синхронизацию",
            summary="Синхронизация",
            kind="task",
        )

        # Remote spoke peeks inbox without mutating state
        items, has_more = client.peek_inbox(["worker-node"], limit=5)
        self.assertFalse(has_more)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], sent["id"])
        self.assertEqual(items[0]["state"], "queued")

        # Remote spoke offers and acks
        offered = client.offer("worker-node")
        self.assertEqual(len(offered), 1)
        self.assertEqual(offered[0]["id"], sent["id"])
        acked = client.acknowledge("worker-node", sent["id"], evidence={"note": "done"})
        self.assertEqual(acked["state"], "delivered-to-context")

        # Remote spoke sends STOP back to hub and then cancels it
        stop_rec = client.enqueue(sender="worker-node", recipient="hub-node", message="Пауза", kind="stop")
        self.assertEqual(len(client.active_stops("hub-node")), 1)
        self.assertEqual(len(client.status("worker-node", recipient="hub-node")), 1)
        cancelled = client.cancel("worker-node", stop_rec["id"], "Возобновлено")
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(len(client.active_stops("hub-node")), 0)

        # CLI over HTTP via env vars
        cli_env = {
            **os.environ,
            "ONEAM_BRIDGE_URL": self.url,
            "ONEAM_BRIDGE_TOKEN": self.token,
            "ONEAM_SESSION_ID": "worker-node",
        }
        cli_env.pop("ONEAM_BRIDGE_DB", None)
        cli_env.pop("ONEAM_BRIDGE_DIR", None)

        def run_http_cli(*args):
            return subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "bridge", *args, "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=cli_env,
                check=False,
            )

        hlth = run_http_cli("health")
        self.assertEqual(hlth.returncode, 0, hlth.stderr)
        self.assertEqual(json.loads(hlth.stdout)["mode"], "http")

        sent_cli = run_http_cli("send", "--to", "hub-node", "--message", "Привет с воркера", "--summary", "От воркера")
        self.assertEqual(sent_cli.returncode, 0, sent_cli.stderr)
        msg_id = json.loads(sent_cli.stdout)["id"]
        # Hub sees it directly in local SQLite
        hub_msgs = local.offer("hub-node")
        self.assertEqual([m["id"] for m in hub_msgs], [msg_id])

        local.enqueue(sender="kanban-webhook", recipient="worker-node", message="Noise 1")
        local.enqueue(sender="kanban-webhook", recipient="worker-node", message="Noise 2")
        direct = local.enqueue(sender="hub-node", recipient="worker-node", message="Direct task")
        filtered = client.offer("worker-node", sender="hub-node", limit=1)
        self.assertEqual([m["id"] for m in filtered], [direct["id"]])
        bulk_http = client.cancel_bulk(sender="kanban-webhook", recipient="worker-node", reason="http cleanup")
        self.assertEqual(bulk_http["cancelled_count"], 2)

    def test_load_remote_config_and_session_start_remote_inbox(self):
        fake_home = Path(self.tmp.name) / "home"
        cfg_dir = fake_home / ".config/oneam"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "bridge.env").write_text(
            f"ONEAM_BRIDGE_URL={self.url}\nONEAM_BRIDGE_TOKEN={self.token}\n",
            encoding="utf-8",
        )
        cfg = load_remote_config(home=fake_home, env={})
        self.assertEqual(cfg.url, self.url)
        self.assertEqual(cfg.token, self.token)

        local = SessionBridge(db_path=self.db_path)
        local.enqueue(sender="hub-node", recipient="worker-node", message="Задача для воркера", summary="Тест HTTP inbox")

        sys.path.insert(0, str(REPO / "adapters"))
        import handoff as handoff_mod

        old_env = {k: os.environ.get(k) for k in ("ONEAM_BRIDGE_URL", "ONEAM_BRIDGE_TOKEN", "ONEAM_BRIDGE_DB", "ONEAM_AGENT_ID")}
        try:
            os.environ["ONEAM_BRIDGE_URL"] = self.url
            os.environ["ONEAM_BRIDGE_TOKEN"] = self.token
            os.environ["ONEAM_AGENT_ID"] = "worker-node"
            os.environ.pop("ONEAM_BRIDGE_DB", None)
            text = handoff_mod.resolve_bridge_inbox(fake_home, config={"session_bridge": True}, root=fake_home)
            self.assertIsNotNone(text)
            self.assertIn("Тест HTTP inbox", text)
            self.assertIn("hub-node → worker-node", text)

            # Outage must remain distinguishable from an empty inbox.
            os.environ["ONEAM_BRIDGE_URL"] = "http://127.0.0.1:1"
            self.assertIn(
                "ERROR", handoff_mod.resolve_bridge_inbox(fake_home, config={"session_bridge": True, "session_bridge_timeout_sec": 1}, root=fake_home)
            )
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


    def test_alias_rig_agy_default_revision_and_status_to_only(self):
        local = SessionBridge(db_path=self.db_path)
        client = RemoteSessionBridge(url=self.url, token=self.token)

        # topic without revision defaults to revision=1
        rec = local.enqueue(sender="gemini", recipient="agy", message="Привет на алиас", topic="alias-topic")
        self.assertEqual(rec["recipient"], "rig")
        self.assertEqual(rec["revision"], 1)

        # Insert legacy row with raw recipient='agy' directly into SQLite to verify backward compat
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO messages(id, sender, recipient, kind, priority, created, state, body, summary, digest, idem, active_stop) "
                "VALUES ('legacy-agy-1', 'worker-node', 'agy', 'task', 0, 1000, 'queued', 'Старое письмо', 'Legacy', 'd1', 'idem-legacy', 0)"
            )
            conn.commit()
        finally:
            conn.close()

        # status(None, recipient='rig') works locally and over HTTP, returning both rig and legacy agy rows
        local_rows = local.status(None, recipient="rig")
        self.assertEqual({r["id"] for r in local_rows}, {rec["id"], "legacy-agy-1"})
        http_rows = client.status(None, recipient="rig")
        self.assertEqual({r["id"] for r in http_rows}, {rec["id"], "legacy-agy-1"})

        # CLI: send --topic without --revision and status --to without --actor
        clean_env = {k: v for k, v in os.environ.items() if k not in ("ONEAM_SESSION_ID", "CODEX_THREAD_ID", "ONEAM_BRIDGE_URL", "ONEAM_BRIDGE_TOKEN")}
        send_res = subprocess.run(
            [sys.executable, str(REPO / "bin/oneam"), "bridge", "send", "--db", str(self.db_path),
             "--from", "gemini", "--to", "agy", "--topic", "cli-default-rev", "--message", "Проверка", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_env, check=False,
        )
        self.assertEqual(send_res.returncode, 0, send_res.stderr)
        send_payload = json.loads(send_res.stdout)
        self.assertEqual(send_payload["recipient"], "rig")
        self.assertEqual(send_payload["revision"], 1)

        st_res = subprocess.run(
            [sys.executable, str(REPO / "bin/oneam"), "bridge", "status", "--db", str(self.db_path),
             "--to", "rig", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_env, check=False,
        )
        self.assertEqual(st_res.returncode, 0, st_res.stderr)
        st_ids = {m["id"] for m in json.loads(st_res.stdout)["messages"]}
        self.assertIn("legacy-agy-1", st_ids)
        self.assertIn(send_payload["id"], st_ids)

        # offer("rig") and acknowledge("rig", "legacy-agy-1") handle legacy agy row seamlessly
        offered = local.offer("rig")
        self.assertIn("legacy-agy-1", {m["id"] for m in offered})
        acked = local.acknowledge("rig", "legacy-agy-1")
        self.assertEqual(acked["state"], "delivered-to-context")


if __name__ == "__main__":
    unittest.main()
