"""Storage boundary, read isolation and rollback."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge import BridgeError, SessionBridge, SQLiteStorage
from bridge.sqlite_storage import SQLiteTransaction


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store #1.sqlite"
        self.storage = SQLiteStorage(self.path)
        self.bridge = SessionBridge(storage=self.storage)

    def test_missing_snapshot_does_not_create_database(self):
        self.assertEqual(self.bridge.status(recipient="worker", pending_only=True), [])
        self.assertEqual(self.bridge.active_stops("worker"), [])
        self.assertEqual(self.bridge.peek_inbox(["worker"]), ([], False))
        self.assertFalse(self.path.exists())
        with self.assertRaises(BridgeError):
            SessionBridge(self.path, storage=self.storage)

    def test_snapshot_during_write_projects_expiry_without_mutation(self):
        def send(kind):
            return self.bridge.enqueue(
                sender="sender", recipient="worker", message=kind, kind=kind, now=1,
                expires_at=None if kind == "stop" else "2000-01-01T00:00:00Z",
            )

        send("status")
        task = send("task")
        stop = send("stop")
        with closing(sqlite3.connect(self.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE messages SET active_stop=0")
            rows = self.bridge.status(recipient="worker", pending_only=True)
            self.assertEqual([r["id"] for r in rows], [stop["id"], task["id"]])
            self.assertEqual(rows[1]["state"], "needs-review")
            self.assertEqual(self.bridge.active_stops("worker")[0]["id"], stop["id"])
            items, more = self.bridge.peek_inbox(["worker"])
            self.assertFalse(more)
            self.assertEqual([r["id"] for r in items], [stop["id"]])
            writer.rollback()
            self.assertEqual(writer.execute("SELECT state, body FROM messages ORDER BY seq").fetchall(),
                             [("queued", k) for k in ("status", "task", "stop")])

    def test_cancel_and_notice_rollback_together(self):
        msg = self.bridge.enqueue(sender="sender", recipient="worker", kind="stop", message="halt")
        self.bridge.offer("worker")
        with patch.object(SQLiteTransaction, "insert_control", side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):
                self.bridge.cancel("sender", msg["id"], "resolved")
        self.assertEqual(self.bridge.active_stops("worker")[0]["id"], msg["id"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT state, body, cancelled FROM messages").fetchall(),
                             [("offered", "halt", None)])

    def test_injected_reader_needs_no_sqlite(self):
        class Backend:
            @contextmanager
            def read(self):
                yield self

            def stops(self, recipients):
                return [{"recipient": recipients[0]}]

            def write(self):
                raise AssertionError("unexpected write")

        bridge = SessionBridge(storage=Backend())
        self.assertEqual(bridge.active_stops("worker"), [{"recipient": "worker"}])
        self.assertIsNone(bridge.db_path)
