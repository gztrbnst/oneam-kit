"""Integration checks with a temporary vault, no network or chat archival."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from handoff_auto.core import DEFAULT_SECTIONS, run_auto_handoff, read_state
from handoff_auto.models import IdleSession


class Fake:
    def __init__(self, *items):
        self.items = items
        self.name = items[0].adapter

    def is_available(self):
        return True

    def list_idle_sessions(self, **kwargs):
        return self.items

    def extract_digest(self, item, **kwargs):
        return item.title


def summary(marker):
    return "# Handoff: demo\n\n" + "\n\n".join(
        f"## {title}\n- {marker}" for title in DEFAULT_SECTIONS)


class Owners(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.scope = self.home / "vault/work"
        self.group = self.home / "projects/demo-wt"
        self.shared = self.scope / "handoffs/demo.md"
        self.state = self.home / "state.json"
        cfg = self.home / ".config/oneam/config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps(dict(root=str(self.scope.parent), default_scope="work",
            projects_dir=str(self.home / "projects"),
            handoff_contours=[dict(name="demo", path=str(self.group))],
            handoff_lanes=dict(demo=["dev", "fixes", "agy"]))), encoding="utf-8")
        self.shared.parent.mkdir(parents=True)
        self.shared.write_text(summary("baseline"), encoding="utf-8")

    def session(self, role, marker, age=4000):
        client = "antigravity" if role == "agy" else "codex"
        return IdleSession(client, marker, str(self.group / role / "src"),
                           time.time() - age, title=marker)

    def apply(self, session, wait=None):
        def generate(slug, old, digest, *args):
            if wait:
                wait()
            return summary(session.title)
        return run_auto_handoff(home=self.home, state_file=self.state, env={},
            adapters=[Fake(session)], apply=True, no_archive=True, generator=generate)

    def test_parallel_then_late(self):
        barrier = threading.Barrier(3, timeout=10)
        owners = ["dev", "fixes", "agy"]
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(self.apply, self.session(r, r+"-OK"), barrier.wait) for r in owners]
            for job in jobs:
                self.assertFalse(job.result().errors)
        before = self.shared.read_bytes()
        for role in owners:
            self.assertIn(role+"-OK", before.decode())
        self.assertIn(b"baseline", before)
        self.assertEqual(len(read_state(self.state)), 3)
        late = self.apply(self.session("dev", "older", 8000))
        self.assertFalse(late.errors)
        self.assertEqual(before, self.shared.read_bytes())
        self.assertIn("older", (self.scope / "log/demo.md").read_text(encoding="utf-8"))
        self.assertFalse(self.apply(self.session("fixes", "fix-new", 3000)).errors)
        after = self.shared.read_text(encoding="utf-8")
        self.assertIn("fix-new", after)
        self.assertIn("agy-OK", after)
        self.assertIn("dev-OK", after)
        self.assertNotIn("fixes-OK", after)
        self.assertEqual(after.count("<!-- oneam:owners -->"), 1)

    def test_concurrent_manual_edit_not_lost(self):
        s = self.session("dev", "race")
        path = self.shared.parent / "demo/dev.md"
        def edit():
            path.parent.mkdir(exist_ok=True)
            path.write_text(summary("manual"), encoding="utf-8")
        result = self.apply(s, edit)
        self.assertTrue(result.errors)
        self.assertNotIn(s.state_key(), read_state(self.state))
        self.assertIn("manual", path.read_text(encoding="utf-8"))

    def test_ambiguous_workspace(self):
        s = self.session("agy", "ambiguous")
        s.extra["workspace_paths"] = [s.cwd, str(self.home / "projects/another")]
        self.assertEqual(self.apply(s).skipped_counts["no_project"], 1)
        self.assertFalse(read_state(self.state))

    def test_owner_cli_revision_and_folder(self):
        import subprocess
        import os
        import sys
        cli = Path(__file__).resolve().parents[1] / "bin/oneam"
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        folder = self.group / "dev"
        folder.mkdir(parents=True)
        def run(*args):
            return subprocess.run([sys.executable, cli, "handoff", "owner", *args],
                                  cwd=folder, env=env, capture_output=True)
        draft = self.home / "draft.md"
        draft.write_text(summary("dev-manual"), encoding="utf-8")
        args = ["--file", str(draft), "--revision", "new"]
        self.assertEqual(run("fixes", *args).returncode, 2)
        self.assertEqual(run("dev", *args).returncode, 0)
        self.assertEqual(run("dev", *args).returncode, 1)
        self.assertIn("dev-manual", self.shared.read_text(encoding="utf-8"))

    def test_owner_retry_after_failed_publication(self):
        import hashlib
        import os
        import subprocess
        import sys

        cli = Path(__file__).resolve().parents[1] / "bin/oneam"
        folder = self.group / "dev"
        folder.mkdir(parents=True)
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), PYTHONUTF8="1")
        draft = self.home / "draft.md"
        owner = self.shared.parent / "demo/dev.md"
        activity = owner.with_suffix(".md.activity.json")

        def snapshot(path):
            return path.read_bytes() if path.exists() else None

        for marker in ("first", "replacement"):
            old = snapshot(owner)
            revision = "new" if old is None else hashlib.sha256(old).hexdigest()
            draft.write_text(summary(marker), encoding="utf-8")
            cmd = [sys.executable, cli, "handoff", "owner", "dev",
                   "--file", draft, "--revision", revision]
            shared = self.shared.read_bytes()
            damaged = shared + b"\n<!-- oneam:owners -->\n"
            self.shared.write_bytes(damaged)
            paths = [owner, activity, self.scope / "log/demo.md", self.shared]
            before = list(map(snapshot, paths))
            result = subprocess.run(cmd, cwd=folder, env=env, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(list(map(snapshot, paths)), before)

            self.shared.write_bytes(shared)
            result = subprocess.run(cmd, cwd=folder, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(marker, self.shared.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(activity.read_bytes())["sha256"],
                             hashlib.sha256(owner.read_bytes()).hexdigest())

    def test_auto_retry_after_shared_io_error(self):
        from unittest.mock import patch
        from handoff_auto import core

        original = core.atomic_write_text
        def fail_shared(path, text):
            if path.resolve() == self.shared.resolve():
                raise OSError("shared write failed")
            original(path, text)

        session = self.session("dev", "retry-auto")
        before = self.shared.read_bytes()
        with patch.object(core, "atomic_write_text", side_effect=fail_shared):
            result = self.apply(session)
        self.assertIn("shared write failed", str(result.errors))
        self.assertEqual(self.shared.read_bytes(), before)
        self.assertNotIn(session.state_key(), read_state(self.state))
        owner = self.shared.parent / "demo/dev.md"
        self.assertFalse(owner.exists())
        self.assertFalse(owner.with_suffix(".md.activity.json").exists())
        self.assertFalse(self.apply(session).errors)
        self.assertIn("retry-auto", self.shared.read_text(encoding="utf-8"))
        self.assertIn(session.state_key(), read_state(self.state))
