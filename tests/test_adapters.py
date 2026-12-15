import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "adapters"))

from contract import (
    HARNESS_CONTRACTS,
    VALID_ARCHIVE_MODES,
    VALID_BRIDGE_INBOX_MODES,
    VALID_HANDOFF_MODES,
    VALID_SESSION_START_MODES,
    get_contract,
    go_harness_choices,
    render_instructions,
    validate_harness_contracts,
)
sys.path.insert(0, str(REPO))
from handoff_auto.adapters import list_registered_adapters


class HarnessContractTests(unittest.TestCase):
    def test_all_contracts_define_five_points(self):
        self.assertIn("opencode", HARNESS_CONTRACTS)
        self.assertIn("deepseek", HARNESS_CONTRACTS)
        for name, contract in HARNESS_CONTRACTS.items():
            self.assertEqual(contract.name, name)
            self.assertTrue(contract.bootstrap)
            self.assertTrue(contract.instructions_file)
            self.assertTrue(contract.pre_tool_hook)
            self.assertTrue(contract.telemetry)
            self.assertIn(contract.default_profile, ("safe-cloud", "local-full"))
            self.assertIn(contract.session_start, VALID_SESSION_START_MODES)
            self.assertIn(contract.handoff_mode, VALID_HANDOFF_MODES)
            self.assertIn(contract.archive_mode, VALID_ARCHIVE_MODES)
            self.assertIn(contract.bridge_inbox, VALID_BRIDGE_INBOX_MODES)

    def test_contract_sync_with_go_adapters_and_handoff_auto(self):
        issues = validate_harness_contracts(
            REPO,
            go_harnesses=go_harness_choices(),
            registered_handoff_adapters=list_registered_adapters(),
        )
        self.assertEqual(issues, [])
        self.assertEqual(get_contract("antigravity").archive_mode, "deferred")
        self.assertEqual(get_contract("codex").archive_mode, "direct")
        self.assertEqual(get_contract("web-chat").handoff_mode, "push")
        self.assertEqual(get_contract("web-chat").handoff_adapter, "push")

    def test_render_instructions_profiles_safe_cloud_and_local_full(self):
        cloud = render_instructions("opencode", profile="safe-cloud")
        self.assertIn("profile=safe-cloud", cloud)
        self.assertIn("oneam rig ask", cloud)
        self.assertIn("oneam rails check --staged", cloud)
        self.assertIn("oneam bridge stops", cloud)

        local = render_instructions("deepseek")
        self.assertEqual(get_contract("deepseek").default_profile, "local-full")
        self.assertIn("profile=local-full", local)
        self.assertIn("Локальный профиль", local)

        minimal = render_instructions("codex", include_rails=False, include_bridge=False)
        self.assertNotIn("oneam rails", minimal)
        self.assertNotIn("oneam bridge", minimal)

        with self.assertRaises(ValueError):
            render_instructions("opencode", profile="unknown")


class AdapterCliAndOpenCodeInstallerTests(unittest.TestCase):
    def test_cli_adapter_list_show_render_and_no_overwrite_without_force(self):
        lst = subprocess.run(
            [sys.executable, str(REPO / "bin/oneam"), "adapter", "list", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(lst.returncode, 0, lst.stderr)
        names = {item["name"] for item in json.loads(lst.stdout)["harnesses"]}
        self.assertTrue({"antigravity", "codex", "opencode", "hermes", "claude", "deepseek"}.issubset(names))

        shw = subprocess.run(
            [sys.executable, str(REPO / "bin/oneam"), "adapter", "show", "opencode", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(shw.returncode, 0, shw.stderr)
        self.assertEqual(json.loads(shw.stdout)["skills_dir"], "~/.config/opencode/skills")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "AGENTS.md"
            first = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "adapter", "render", "opencode", "--profile", "safe-cloud", "--out", str(out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("OpenCode", out.read_text(encoding="utf-8"))

            second = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "adapter", "render", "opencode", "--profile", "local-full", "--out", str(out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(second.returncode, 1)

            forced = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "adapter", "render", "opencode", "--profile", "local-full", "--out", str(out), "--force"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertIn("profile=local-full", out.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "POSIX install.sh test")
    def test_opencode_installer_preserves_existing_skill_and_go_dry_run_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
            existing = home / ".config/opencode/skills/oneam-wiki"
            existing.mkdir(parents=True)
            marker = existing / "SKILL.md"
            marker.write_text("custom user skill\n", encoding="utf-8")

            inst = subprocess.run(
                [str(REPO / "install.sh"), "--target", "opencode", "--all"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(inst.returncode, 0, inst.stderr)
            self.assertEqual(marker.read_text(encoding="utf-8"), "custom user skill\n")
            self.assertTrue((home / ".config/opencode/skills/oneam-handoff/SKILL.md").is_file())
            self.assertTrue((home / ".local/bin/oneam").is_symlink())

            proj = home / "projects/demo"
            proj.mkdir(parents=True)
            go_proc = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "go", "opencode", str(proj), "--model", "local", "--dry-run"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                check=False,
            )
            self.assertEqual(go_proc.returncode, 0, go_proc.stderr)
            self.assertIn("opencode -m local", go_proc.stdout)

            doc = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "doctor"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                check=False,
            )
            self.assertIn(".config/opencode/skills", doc.stdout)
            self.assertIn("OK контракт харнессов синхронизирован", doc.stdout)

    def test_doctor_warns_on_stale_pending_archive_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            pending = home / ".local/state/oneam/pending-archive.json"
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entries": {
                            "antigravity:stale-1": {
                                "adapter": "antigravity",
                                "session_id": "stale-1",
                                "project": "demo",
                                "handed_off_at": 1_000_000.0,
                                "queued_at": 1_000_000.0,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
            doc = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "doctor"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                check=False,
            )
            self.assertIn("OK контракт харнессов синхронизирован", doc.stdout)
            self.assertIn("WARN pending-archive: 1 просроченных (>48ч)", doc.stdout)


if __name__ == "__main__":
    unittest.main()
