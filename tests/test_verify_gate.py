import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "skills/kit/verify-before-done/scripts/check_verify_gate.py"


def _load_gate_module():
    spec = importlib.util.spec_from_file_location("check_verify_gate", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests/test_app.py").write_text(
        "from src.app import add\n\n"
        "def test_add():\n"
        "    assert add(1, 2) == 3\n"
        "    assert add(0, 0) == 0\n",
        encoding="utf-8",
    )
    (repo / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


class VerifyGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gate = _load_gate_module()

    def test_clean_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            res = self.gate.evaluate_gate(repo)
            self.assertTrue(res["git"])
            self.assertFalse(res["tests_touched"])
            self.assertFalse(res["rules_touched"])
            self.assertEqual(res["warn_count"], 0)
            self.assertFalse(res["independent_review_recommended"])

    def test_prod_code_only_no_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "src/app.py").write_text("def add(a, b):\n    return int(a + b)\n", encoding="utf-8")
            res = self.gate.evaluate_gate(repo)
            self.assertFalse(res["tests_touched"])
            self.assertFalse(res["rules_touched"])
            self.assertFalse(res["independent_review_recommended"])

    def test_new_test_file_no_false_positive(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "tests/test_extra.py").write_text(
                "def test_ok():\n    assert 2 * 2 == 4\n",
                encoding="utf-8",
            )
            res = self.gate.evaluate_gate(repo)
            self.assertTrue(res["tests_touched"])
            self.assertEqual(res["warn_count"], 0)
            self.assertFalse(res["independent_review_recommended"])
            self.assertEqual(len(res["test_files"]), 1)
            self.assertIsNone(res["test_files"][0]["sha256_before"])
            self.assertIsNotNone(res["test_files"][0]["sha256_after"])

    def test_skip_and_trivial_assert_trigger_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "tests/test_app.py").write_text(
                "import pytest\n\n"
                "@pytest.mark.skip(reason='flaky')\n"
                "def test_add():\n"
                "    assert True\n",
                encoding="utf-8",
            )
            res = self.gate.evaluate_gate(repo)
            self.assertTrue(res["tests_touched"])
            kinds = {s["kind"] for s in res["weakening_signals"] if s["severity"] == "warn"}
            self.assertIn("pytest_skip", kinds)
            self.assertIn("trivial_assert_true", kinds)
            self.assertTrue(res["independent_review_recommended"])
            self.assertNotEqual(
                res["test_files"][0]["sha256_before"],
                res["test_files"][0]["sha256_after"],
            )

            # CLI --strict должен вернуть 1
            proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--repo", str(repo), "--strict", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertGreaterEqual(payload["warn_count"], 2)

    def test_assert_count_decreased_triggers_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "tests/test_app.py").write_text(
                "from src.app import add\n\n"
                "def test_add():\n"
                "    assert add(1, 2) == 3\n",
                encoding="utf-8",
            )
            res = self.gate.evaluate_gate(repo)
            kinds = {s["kind"] for s in res["weakening_signals"] if s["severity"] == "warn"}
            self.assertIn("assert_count_decreased", kinds)
            self.assertTrue(res["independent_review_recommended"])

    def test_assert_refactored_is_info_not_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "tests/test_app.py").write_text(
                "from src.app import add\n\n"
                "def test_add():\n"
                "    assert add(1, 2) == 3\n"
                "    assert add(0, 0) == 0 and add(-1, 1) == 0\n",
                encoding="utf-8",
            )
            res = self.gate.evaluate_gate(repo)
            self.assertEqual(res["warn_count"], 0)
            info_kinds = {s["kind"] for s in res["weakening_signals"] if s["severity"] == "info"}
            self.assertIn("assert_refactored", info_kinds)
            self.assertFalse(res["independent_review_recommended"])

    def test_rules_change_records_sha_and_recommends_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "AGENTS.md").write_text("# Rules\nUpdated\n", encoding="utf-8")
            res = self.gate.evaluate_gate(repo)
            self.assertFalse(res["tests_touched"])
            self.assertTrue(res["rules_touched"])
            self.assertTrue(res["independent_review_recommended"])
            self.assertEqual(len(res["rule_files"]), 1)
            self.assertNotEqual(
                res["rule_files"][0]["sha256_before"],
                res["rule_files"][0]["sha256_after"],
            )

    def test_non_git_directory_graceful(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self.gate.evaluate_gate(Path(tmp))
            self.assertFalse(res["git"])
            self.assertEqual(res["warn_count"], 0)

    def test_string_literal_skip_no_false_positive(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "tests/test_fixture.py").write_text(
                'SAMPLE = "@pytest.mark.skip(reason=\'x\')"\n'
                "def test_sample():\n"
                '    assert "skip" in SAMPLE\n',
                encoding="utf-8",
            )
            res = self.gate.evaluate_gate(repo)
            self.assertTrue(res["tests_touched"])
            self.assertEqual(res["warn_count"], 0)
            self.assertFalse(res["independent_review_recommended"])

    def test_rename_test_outside_tests_triggers_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            _git(repo, "mv", "tests/test_app.py", "src/moved_away.py")
            res = self.gate.evaluate_gate(repo)
            self.assertTrue(res["tests_touched"])
            kinds = {s["kind"] for s in res["weakening_signals"] if s["severity"] == "warn"}
            self.assertIn("test_file_deleted", kinds)
            self.assertTrue(res["independent_review_recommended"])

    def test_staged_and_base_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "tests/test_app.py").write_text(
                "from src.app import add\n\n"
                "def test_add():\n"
                "    assert add(1, 2) == 3\n"
                "    assert add(0, 0) == 0\n"
                "    assert add(2, 2) == 4\n",
                encoding="utf-8",
            )
            # Не staged -> --staged ничего не видит
            res_staged_empty = self.gate.evaluate_gate(repo, staged=True)
            self.assertFalse(res_staged_empty["tests_touched"])

            _git(repo, "add", "tests/test_app.py")
            res_staged = self.gate.evaluate_gate(repo, staged=True)
            self.assertTrue(res_staged["tests_touched"])
            self.assertEqual(res_staged["warn_count"], 0)

            _git(repo, "commit", "-m", "add assert")
            res_base = self.gate.evaluate_gate(repo, base="HEAD~1")
            self.assertTrue(res_base["tests_touched"])
            self.assertEqual(res_base["warn_count"], 0)


if __name__ == "__main__":
    unittest.main()
