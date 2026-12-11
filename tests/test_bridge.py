import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge.ext_adapter import pull_from_oneam_bridge, push_to_oneam_bridge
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


class SessionBridgeCliTests(unittest.TestCase):
    def test_cli_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "bridge.sqlite"
            env = {**os.environ, "ONEAM_SESSION_ID": "coord-cli"}

            def run_cli(*args):
                return subprocess.run(
                    [sys.executable, str(REPO / "bin/oneam"), "bridge", *args, "--db", str(db), "--json"],
                    capture_output=True,
                    text=True,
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


if __name__ == "__main__":
    unittest.main()
