"""One behavioral contract, exercised through both public Bridge clients."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier, Thread
import unittest
from unittest.mock import Mock, patch

from bridge.http_transport import RemoteSessionBridge, serve_bridge
from bridge.store import BridgeError, SessionBridge, wake_body


class BridgeContract:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "contract.sqlite"
        self.owner = SessionBridge(db_path=self.path)
        self.client = self.connect()

    def send(self, message="private payload", **options):
        return self.client.enqueue(sender="sender", recipient="worker", message=message, **options)

    def pending(self):
        return self.client.status(recipient="worker", pending_only=True)

    def test_parallel_replay(self):
        gate = Barrier(2, timeout=10)

        def replay():
            gate.wait()
            return self.send(idempotency_key="same")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(replay) for _ in range(2)]
            first, second = [future.result(timeout=20) for future in futures]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual([row["id"] for row in self.pending()], [first["id"]])
        with self.assertRaises(BridgeError):
            self.send("changed", idempotency_key="same")

    def test_revision_and_delivery(self):
        first = self.send(topic="work", revision=1)
        with self.assertRaises(BridgeError):
            self.send("conflict", topic="work", revision=1)
        latest = self.send("new payload", topic="work", revision=2, supersedes=first["id"])
        items, more = self.client.peek_inbox(["worker"])
        self.assertFalse(more)
        self.assertEqual([item["id"] for item in items], [latest["id"]])
        for rows in (items, self.pending()):
            self.assertNotIn("new payload", str(rows))
            self.assertEqual(rows[0]["state"], "queued")
        offered = self.client.offer("worker")
        self.assertEqual([row["message"] for row in offered], ["new payload"])
        self.assertEqual(self.pending()[0]["state"], "offered")
        self.assertEqual(self.client.offer("worker"), [])
        ack = self.client.acknowledge("worker", latest["id"], evidence={"source": "test"})
        self.assertEqual(ack["state"], "delivered-to-context")
        self.assertEqual(self.pending(), [])

    def test_stop_alias_and_cancel(self):
        with patch.dict("bridge.store.DEFAULT_AGENT_ALIASES", {"alias": "worker"}):
            stop = self.client.enqueue(sender="sender", recipient="alias", message="halt", kind="stop")
            self.assertEqual(self.client.active_stops("worker")[0]["id"], stop["id"])
            self.assertEqual(self.client.active_stops("alias")[0]["id"], stop["id"])
            with self.assertRaises(BridgeError):
                self.client.cancel("other", stop["id"], "denied")
            self.assertTrue(self.pending()[0]["active_stop"])
            self.client.cancel("sender", stop["id"], "resolved")
            self.assertEqual(self.client.active_stops("alias"), [])
            self.assertEqual(self.pending(), [])

    def test_ttl_and_history(self):
        past = "2000-01-01T00:00:00Z"
        self.send(kind="status", expires_at=past)
        review = self.send(expires_at=past)
        oldest = self.send()
        for index in range(201):
            self.send(idempotency_key=f"item-{index}")
        rows = self.pending()
        self.assertEqual(len(rows), 200)
        self.assertEqual([row["id"] for row in rows[:2]], [review["id"], oldest["id"]])
        self.assertEqual(rows[0]["state"], "needs-review")
        items, more = self.client.peek_inbox(["worker"], limit=1)
        self.assertTrue(more)
        self.assertEqual(items[0]["id"], oldest["id"])

    def test_wake_metadata(self):
        self.send()
        # The owner drives wake transitions until the remote API supports them.
        token = self.owner.reserve_wake("worker")
        self.assertIsNotNone(token)
        self.assertIsNone(self.owner.reserve_wake("worker"))
        self.owner.finish_wake("worker", token, transport="test")
        rows = self.pending()
        self.assertEqual(rows[0]["wake"]["state"], "wake-pending")
        self.assertNotIn(token, str(rows))
        self.assertTrue(self.owner.observe_wake("worker", wake_body(token, "sender")))
        self.assertEqual(self.pending()[0]["wake"]["state"], "not-requested")


class LocalContract(BridgeContract, unittest.TestCase):
    def connect(self):
        return self.owner

    def test_busy_before_transaction(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                conn = Mock()
                conn.execute.side_effect = [sqlite3.OperationalError("database is locked")] + [None] * 8
                clock = [0, 6 if timeout else 1]
                with patch("bridge.store.sqlite3.connect", return_value=conn), \
                        patch("bridge.store.time.monotonic", side_effect=clock), \
                        patch.object(self.owner, "_ensure_schema"):
                    if timeout:
                        with self.assertRaises(sqlite3.OperationalError):
                            with self.owner._transaction():
                                self.fail("transaction started after timeout")
                        self.assertEqual(conn.execute.call_count, 1)
                    else:
                        with self.owner._transaction():
                            pass
                        calls = [call.args[0] for call in conn.execute.call_args_list]
                        self.assertEqual(calls[0], calls[1])
                        self.assertEqual(calls.count("BEGIN IMMEDIATE"), 1)
                    conn.close.assert_called_once()


class HttpContract(BridgeContract, unittest.TestCase):
    def connect(self):
        token = "contract-fixture-only"
        server = serve_bridge(host="127.0.0.1", port=0, db_path=self.path, token=token)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return RemoteSessionBridge(url=f"http://127.0.0.1:{server.server_port}", token=token)
