"""Cross-check startup, CLI and background handoff routing without user data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from handoff_auto.core import load_auto_config, resolve_session_slug
from adapters.handoff import handoff_candidates, workspace_slug


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "vault"
        self.group = self.home / "projects" / "product-wt"
        self.dev = self.group / "dev"
        self.dev.mkdir(parents=True)
        self.config = dict(root=str(self.root), default_scope="work", handoff_contours=[
            dict(name="product", path=str(self.group)),
            dict(name="manual", path=str(self.group / "docs")),
            dict(name="product-docs", path=str(self.home / "docs" / "product")),
        ])
        config = self.home / ".config/oneam/config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps(self.config), encoding="utf-8")
        self.cfg = load_auto_config(home=self.home)
        self.config["projects_dir"] = str(self.home / "projects")

    def test_paths(self):
        for path, key in [
            (self.dev, "product"), (self.group / "fixes" / "src", "product"),
            (self.group / "docs" / "src", "manual"), (self.root, "hq"),
            (self.home / "projects/product/src", "product"),
            (self.home / "projects/product-wt-other/dev", "product-wt-other"),
            (self.home / "docs/product", "product-docs"),
        ]:
            with self.subTest(path=path):
                session = SimpleNamespace(cwd=str(path), extra={})
                self.assertEqual(resolve_session_slug(session, self.cfg), key)
                _, target = handoff_candidates(path, self.config, self.root)
                self.assertEqual(target, self.root / "work/handoffs" / (key + ".md"))
        self.assertEqual(workspace_slug(self.dev, self.root), "dev")
        outside = SimpleNamespace(cwd=str(self.home / "unmanaged"), extra={})
        self.assertIsNone(resolve_session_slug(outside, self.cfg))
        outside.extra["project_slug"] = "explicit"
        self.assertEqual(resolve_session_slug(outside, self.cfg), "explicit")

    def test_hook_and_context(self):
        target = self.root / "work/handoffs/product.md"
        target.parent.mkdir(parents=True)
        target.write_text("shared marker", encoding="utf-8")
        (target.parent / "dev.md").write_text("wrong marker", encoding="utf-8")
        env = dict(HOME=str(self.home), USERPROFILE=str(self.home), PYTHONUTF8="1",
                   PYTHONDONTWRITEBYTECODE="1", PATH=os.defpath)
        for key in ("SYSTEMROOT", "COMSPEC", "TEMP", "TMP"):
            if key in os.environ:
                env[key] = os.environ[key]
        def run(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, *args], env=env, cwd=self.dev,
                input=json.dumps({"cwd": str(self.dev)}).encode()))
        cli = run(REPO / "bin/oneam", "context", "--json")
        self.assertEqual(cli["slug"], "product")
        hook = run(REPO / "adapters/codex/hooks/session_handoff.py")
        for value in (cli["handoff"], hook["hookSpecificOutput"]["additionalContext"]):
            self.assertIn("shared marker", value)
            self.assertNotIn("wrong marker", value)

    def test_wiki_navigation_without_handoff_and_multi_root(self):
        for name in ("common/index", "common/contributing", "product/index"):
            page = self.root / f"work/wiki/{name}.md"
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text("body must stay on disk", encoding="utf-8")
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        def start(adapter, payload):
            output = json.loads(subprocess.check_output(
                [sys.executable, REPO / f"adapters/{adapter}/hooks/session_handoff.py"],
                env=env, cwd=self.dev, input=json.dumps(payload).encode()))
            if adapter == "codex":
                return output["hookSpecificOutput"]["additionalContext"]
            return output["injectSteps"][0]["systemMessage"]["systemMessage"]

        paths = [str(self.home / "other"), str(self.group)]
        target = self.root / "work/handoffs/product.md"
        target.parent.mkdir(parents=True)
        for state in ("missing", "fresh", "oversized", "stale"):
            if state != "missing":
                target.write_text("marker" * (2000 if state == "oversized" else 1), encoding="utf-8")
            if state == "stale":
                os.utime(target, (100, 100))
            for adapter in ("codex", "antigravity"):
                ctx = start(adapter, dict(cwd=str(self.dev), workspacePaths=paths))
                for token in ("wiki/common/index.md", "wiki/product/index.md",
                              "oneam-wiki", "oneam-lint", "common/contributing.md"):
                    self.assertIn(token, ctx)
                self.assertNotIn("body must stay on disk", ctx)
                self.assertEqual("marker" in ctx, state == "fresh")
                if state in ("oversized", "stale"):
                    self.assertIn("Handoff ", ctx)
        ctx = start("antigravity", dict(workspacePaths=paths))
        self.assertIn("oneam context --json", ctx)
        self.assertNotIn("wiki/product/index.md", ctx)
