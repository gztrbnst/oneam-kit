"""One behavioral contract, exercised through both public Bridge clients."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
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

    def test_wake_retry_and_stale_token(self):
        self.assertIsNone(self.client.reserve_wake("worker"))
        self.send()
        first = self.client.reserve_wake("worker")
        self.client.finish_wake("worker", first, error="failed")
        self.assertEqual(self.pending()[0]["wake"]["state"], "wake-failed")
        self.assertIsNone(self.client.reserve_wake("worker"))
        second = self.client.reserve_wake("worker", retry=True)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.client.finish_wake("worker", first)
        self.assertEqual(self.pending()[0]["wake"]["state"], "reserved")
        self.assertFalse(self.client.observe_wake("worker", wake_body(first, "sender")))
        self.client.finish_wake("worker", second, uncertain=True)
        self.assertEqual(self.pending()[0]["wake"]["state"], "uncertain")
        self.assertIsNotNone(self.client.reserve_wake("worker", retry=True))

    def test_wake_metadata(self):
        self.send()
        token = self.client.reserve_wake("worker")
        self.assertIsNotNone(token)
        self.assertIsNone(self.client.reserve_wake("worker"))
        self.client.finish_wake("worker", token, transport="test")
        rows = self.pending()
        self.assertEqual(rows[0]["wake"]["state"], "wake-pending")
        self.assertNotIn(token, str(rows))
        self.assertTrue(self.client.observe_wake("worker", wake_body(token, "sender")))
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
                with patch("bridge.sqlite_storage.sqlite3.connect", return_value=conn), \
                        patch("bridge.sqlite_storage.time.monotonic", side_effect=clock), \
                        patch.object(self.owner.storage, "_ensure_schema"):
                    if timeout:
                        with self.assertRaises(sqlite3.OperationalError):
                            with self.owner.storage.write():
                                self.fail("transaction started after timeout")
                        self.assertEqual(conn.execute.call_count, 1)
                    else:
                        with self.owner.storage.write():
                            pass
                        calls = [call.args[0] for call in conn.execute.call_args_list]
                        self.assertEqual(calls[0], calls[1])
                        self.assertEqual(calls.count("BEGIN IMMEDIATE"), 1)
                    conn.close.assert_called_once()


class HttpContract(BridgeContract, unittest.TestCase):
    def connect(self):
        token = "contract-fixture-only"
        policy = self.path.with_suffix(".json")
        policy.write_text(json.dumps({
            "worker-client": {"token": token, "grants": {
                "read": ["worker"], "deliver": ["worker"], "wake": ["worker"], "send": ["sender"],
            }},
            "reader": {"token": "read-only", "grants": {"read": ["worker"]}},
            "other": {"token": "other-client", "grants": {
                "read": ["other"], "deliver": ["other"], "wake": ["other"], "send": ["other"],
            }},
        }), encoding="utf-8")
        server = serve_bridge(host="127.0.0.1", port=0, db_path=self.path, clients_file=policy)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return RemoteSessionBridge(url=f"http://127.0.0.1:{server.server_port}", token=token)

    def test_wake_only_transmits_marker(self):
        marker = "BRIDGE-WAKE:00000000-0000-4000-8000-000000000000;"
        with patch.object(self.client, "_request", return_value={"observed": True}) as request:
            self.assertFalse(self.client.observe_wake("worker", "BRIDGE-WAKE:private text;"))
            request.assert_not_called()
            self.assertTrue(self.client.observe_wake("worker", marker + "private text"))
            request.assert_called_once_with("POST", "/v1/wakes/observe",
                                            body={"recipient": "worker", "marker": marker})

    def test_client_boundaries(self):
        record = self.send()
        reader = RemoteSessionBridge(url=self.client.base_url, token="read-only")
        other = RemoteSessionBridge(url=self.client.base_url, token="other-client")
        rows = reader.status(recipient="worker", pending_only=True)
        self.assertEqual(rows[0]["id"], record["id"])
        self.assertNotIn("private payload", str(rows))
        with patch.dict("bridge.store.DEFAULT_AGENT_ALIASES", {"alias": "worker"}):
            for operation in (
                lambda: reader.offer("worker"),
                lambda: reader.reserve_wake("worker"),
                lambda: other.offer("alias"),
                lambda: other.peek_inbox(["other", "worker"]),
                lambda: other.status("worker"),
                lambda: other.active_stops("worker"),
                lambda: other.reserve_wake("worker"),
                lambda: other.finish_wake("worker", "stale"),
                lambda: other.observe_wake("worker", "BRIDGE-WAKE:00000000-0000-4000-8000-000000000000;"),
                lambda: other.enqueue(sender="sender", recipient="other", message="no"),
                lambda: other.cancel("sender", record["id"], "no"),
                lambda: other.cancel_bulk(sender="sender"),
                lambda: other.register_session("worker"),
                lambda: reader.list_sessions(),
            ):
                with self.assertRaisesRegex(BridgeError, "403"):
                    operation()
        self.assertEqual(self.pending()[0]["state"], "queued")
        self.client.offer("worker")
        with self.assertRaisesRegex(BridgeError, "403"):
            reader.acknowledge("worker", record["id"])
        self.assertEqual(self.pending()[0]["state"], "offered")
        with self.assertRaisesRegex(BridgeError, "401"):
            RemoteSessionBridge(url=self.client.base_url, token="unknown").offer("worker")

    def test_invalid_policy(self):
        path = self.path.with_suffix(".bad")
        entry = {"token": "same", "grants": {}}
        for data in ({}, {"a": entry, "b": entry}, {"a": {"token": "x", "grants": {"typo": []}}}):
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(BridgeError):
                serve_bridge(port=0, db_path=self.path, clients_file=path)
