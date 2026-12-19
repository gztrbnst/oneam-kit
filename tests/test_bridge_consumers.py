"""The server owns SQLite. Clients have a separate home and no usable DB path."""

import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from adapters.handoff import resolve_bridge_inbox
from kanban.webhook import serve_webhook
from mcp_server import tools

BIN = Path(__file__).resolve().parents[1] / "bin"


# Parent mocks do not propagate to subprocesses. Fail even on an attempted
# SQLite connection that the CLI would catch and report as a generic ERROR.
RUN_CLIENT = """
import os, runpy, sys
def audit(event, args):
    if event == 'sqlite3.connect':
        os._exit(91)
sys.addaudithook(audit)
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(sys.argv[0])
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class ServerConsumers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.home = base / "client"
        self.home.mkdir()
        config = self.home / ".config/oneam/config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"agent_id": "worker"}), encoding="utf-8")
        self.blocked = self.home / "blocked"
        self.blocked.write_text("not a directory", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ONEAM_", "CODEX_THREAD_ID"))}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), ONEAM_BRIDGE_TOKEN="fixture")
        self.server = subprocess.Popen(
            [sys.executable, str(BIN / "oneam"), "bridge", "serve", "--port", "0",
             "--db", str(base / "owner.sqlite")], env=env, stdout=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        self.addCleanup(self.server.stdout.close)
        self.addCleanup(self.stop)
        url = json.loads(self.server.stdout.readline())["listening"]
        env.update(ONEAM_BRIDGE_URL=url, ONEAM_BRIDGE_MODE="server", ONEAM_AGENT_ID="worker",
                   ONEAM_BRIDGE_DB=str(self.blocked / "forbidden.sqlite"))
        override = patch.dict(os.environ, env, clear=True)
        override.start()
        self.addCleanup(override.stop)
        guard = patch("sqlite3.connect", side_effect=AssertionError("client opened SQLite"))
        self.connect = guard.start()
        self.addCleanup(guard.stop)
        self.ctx = tools.McpVaultContext.from_environment(home=self.home, vault_root=self.home)
        hook = serve_webhook(port=0, secret="fixture", filter_mode="all", default_recipient="worker")
        thread = Thread(target=hook.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(hook.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(hook.shutdown)
        self.hook = f"http://127.0.0.1:{hook.server_port}/"

    def stop(self):
        if self.server.poll() is None:
            self.server.terminate()
            self.server.wait(timeout=5)

    def cli(self, name, *args, data="", code=0):
        result = subprocess.run([sys.executable, "-c", RUN_CLIENT, str(BIN / name), *args], input=data, text=True,
                                encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def event(self, number):
        data = json.dumps({"event_name": "task.created", "data": {"task": {"id": number, "title": "test"}}})
        return data, hmac.digest(b"fixture", data.encode(), "sha256").hex()

    def post(self):
        data, signature = self.event(1)
        request = Request(self.hook, data=data.encode(), headers={"X-Vikunja-Signature": signature})
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def kanban(self, code):
        data, signature = self.event(2)
        return self.cli("oneam", "kanban", "webhook-handle", "--secret", "fixture", "--signature",
                        signature, "--filter-mode", "all", "--recipient", "worker", "--json", data=data, code=code)

    def test_consumers_and_outage(self):
        sent = tools.tool_bridge_send(self.ctx, {"sender": "source", "to": "worker", "message": "hello"})
        self.assertIn(sent["id"], resolve_bridge_inbox(self.home))
        self.assertIn("Pending (worker): 1", self.cli("hq-snapshot", "--no-gh", "--log-lines", "0"))
        self.assertIn(sent["id"], self.cli("oneam", "bridge", "status", "--to", "worker", "--json"))
        args = {"recipient": "worker", "message_id": sent["id"]}
        self.assertEqual(tools.tool_bridge_inbox(self.ctx, args)["messages"][0]["message"], "hello")
        self.assertTrue(tools.tool_bridge_ack(self.ctx, args)["ok"])
        self.assertTrue(tools.tool_bridge_verify(self.ctx, args)["acked"])
        self.assertEqual(self.post()["action"], "enqueued")
        self.assertEqual(json.loads(self.kanban(0))["action"], "enqueued")
        self.assertEqual(tools.tool_bridge_inbox(self.ctx, {"recipient": "worker", "mode": "status"})["count"], 4)

        self.stop()
        self.assertIn("ERROR", resolve_bridge_inbox(self.home))
        snapshot = self.cli("hq-snapshot", "--no-gh", "--log-lines", "0")
        self.assertIn("ERROR", snapshot)
        self.assertNotIn("Pending (", snapshot)
        self.assertIn("ERROR", self.cli("oneam", "bridge", "status", "--to", "worker", "--json", code=1))
        with self.assertRaises(tools.McpToolError):
            tools.tool_bridge_inbox(self.ctx, args)
        self.assertIn("ERROR", self.kanban(1))
        with self.assertRaises(HTTPError) as error:
            self.post()
        error.exception.close()
        self.assertEqual(error.exception.code, 503)
        self.connect.assert_not_called()
        self.assertFalse((self.home / ".local/share/oneam/bridge").exists())
