import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

from bridge.client import open_bridge
from bridge.http_transport import RemoteSessionBridge
from bridge.store import BridgeError, SessionBridge


class BridgeSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / ".config/oneam/config.json"
        self.config.parent.mkdir(parents=True)
        self.db = self.home / "unused.sqlite"
        env = patch.dict(os.environ, {"ONEAM_BRIDGE_DB": str(self.db)})
        env.start()
        self.addCleanup(env.stop)
        for key in list(os.environ):
            if key.startswith("ONEAM_BRIDGE_") and key != "ONEAM_BRIDGE_DB":
                del os.environ[key]

    def configure(self, **settings):
        self.config.write_text(json.dumps(settings), encoding="utf-8")

    def test_legacy_and_explicit_selection(self):
        self.assertIsInstance(open_bridge(home=self.home), SessionBridge)
        self.configure(bridge_url="http://config")
        self.assertEqual(open_bridge(home=self.home).base_url, "http://config")
        self.config.with_name("bridge.env").write_text("ONEAM_BRIDGE_URL=http://file\n", encoding="utf-8")
        self.assertEqual(open_bridge(home=self.home).base_url, "http://file")
        os.environ["ONEAM_BRIDGE_URL"] = "http://env"
        self.assertEqual(open_bridge(home=self.home).base_url, "http://env")
        self.assertEqual(open_bridge(home=self.home, url="http://flag").base_url, "http://flag")
        self.assertEqual(open_bridge(home=self.home, db=self.db).db_path, self.db)
        with self.assertRaises(BridgeError):
            open_bridge(home=self.home, db=self.db, url="http://flag")

    def test_mode_priority(self):
        self.configure(bridge_mode="local", bridge_url="http://config")
        self.assertEqual(open_bridge(home=self.home).db_path, self.db)
        self.assertIsInstance(open_bridge(home=self.home, url="http://flag"), RemoteSessionBridge)
        self.config.with_name("bridge.env").write_text("ONEAM_BRIDGE_MODE=server\n", encoding="utf-8")
        self.assertIsInstance(open_bridge(home=self.home), RemoteSessionBridge)
        os.environ["ONEAM_BRIDGE_MODE"] = "local"
        self.assertIsInstance(open_bridge(home=self.home), SessionBridge)

    def test_empty_mode_cannot_disable_configured_server(self):
        self.configure(bridge_mode="server")
        self.config.with_name("bridge.env").write_text("ONEAM_BRIDGE_MODE=\n", encoding="utf-8")
        for value in ("", "  "):
            with self.subTest(value=value), patch.dict(os.environ, ONEAM_BRIDGE_MODE=value):
                with self.assertRaises(BridgeError):
                    open_bridge(home=self.home)
        self.assertFalse(self.db.exists())

    def test_invalid_settings_fail_closed(self):
        for settings in ({"bridge_mode": "server"}, {"bridge_mode": "bad"}, {"bridge_url": 123},
                         {"bridge_url": "http://host:invalid"}, {"bridge_url": "http://["}):
            self.configure(**settings)
            with self.subTest(settings=settings), self.assertRaises(BridgeError):
                open_bridge(home=self.home)
        self.config.write_text("{", encoding="utf-8")
        with self.assertRaises(BridgeError):
            open_bridge(home=self.home)
        self.assertFalse(self.db.exists())

    def test_remote_failure_never_opens_sqlite(self):
        self.configure(bridge_mode="server", bridge_url="http://example.invalid/private-path")
        with patch("bridge.client.SessionBridge") as local, \
                patch("bridge.http_transport.urlopen", side_effect=URLError("private-detail")):
            with self.assertRaises(BridgeError) as error:
                open_bridge(home=self.home).status(recipient="worker")
            self.assertIn("ERROR", str(error.exception))
            self.assertNotIn("private", str(error.exception))
            local.assert_not_called()

    def test_invalid_http_results_are_not_empty_queues(self):
        client = open_bridge(home=self.home, url="http://example.invalid")
        for raw in (b'', b'{}', b'{"ok":false,"messages":[]}', b'{"messages":[42]}'):
            with self.subTest(raw=raw), patch("bridge.http_transport.urlopen") as request:
                request.return_value.__enter__.return_value.read.return_value = raw
                for query in (lambda: client.status(recipient="worker"),
                              lambda: client.peek_inbox(["worker"]), lambda: client.active_stops("worker")):
                    with self.assertRaises(BridgeError):
                        query()

    def test_cli_server_missing_url(self):
        env = dict(os.environ, ONEAM_BRIDGE_MODE="server", HOME=str(self.home), USERPROFILE=str(self.home))
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "bin/oneam"),
             "bridge", "status", "--to", "worker", "--json"],
            env=env, text=True, encoding="utf-8", capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR", json.loads(result.stdout)["error"])
        self.assertFalse(self.db.exists())
