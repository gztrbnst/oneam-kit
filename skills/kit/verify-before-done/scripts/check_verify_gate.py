#!/usr/bin/env python3
"""Облегчённый гейт верификации для навыка verify-before-done (OneAM).

Проверяет в git-репозитории:
- текущую ревизию (HEAD SHA);
- затронуты ли тесты (tests_touched) и правила/скиллы/конфиги проверок (rules_touched);
- SHA-256 затронутых файлов тестов/правил до правки (base) и после (current);
- признаки ослабления проверок в diff тестовых файлов (skip/xfail, assert True,
  чистое уменьшение числа assert) с фильтрацией ложных срабатываний;
- рекомендацию независимой read-only перепроверки (local / grok -p).

По умолчанию неблокирующий (exit 0). Флаг --strict возвращает 1 при наличии warn.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs)/"
    r"|(^|/)test_[^/]+\.py$"
    r"|_test\.py$"
    r"|\.(test|spec)\.[jt]sx?$"
    r"|Test[^/]*\.bsl$",
    re.IGNORECASE,
)

RULE_PATH_RE = re.compile(
    r"(^|/)(AGENTS|CLAUDE)\.md$"
    r"|(^|/)skills/.+/SKILL\.md$"
    r"|(^|/)\.oneam-rails\.json$"
    r"|(^|/)(pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini)$"
    r"|(^|/)\.github/workflows/[^/]+\.ya?ml$",
    re.IGNORECASE,
)

CRITICAL_PATH_RE = re.compile(
    r"(^|/)(install\.sh|rails/|bridge/|mcp_server/|adapters/|bin/)",
    re.IGNORECASE,
)

SKIP_OR_WEAKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("pytest_skip", re.compile(r"^\s*(?:@pytest\.mark\.skip\b|pytest\.skip\s*\()")),
    ("pytest_xfail", re.compile(r"^\s*(?:@pytest\.mark\.xfail\b|pytest\.xfail\s*\()")),
    ("unittest_skip", re.compile(r"^\s*(?:@unittest\.skip\w*\b|self\.skipTest\s*\()")),
    ("js_skip", re.compile(r"^\s*(?:(?:describe|it|test)\.skip\s*\(|x(?:it|describe|test)\s*\()")),
    ("trivial_assert_true", re.compile(r"^\s*(?:assert\s+True\b|self\.assertTrue\s*\(\s*True\s*\))")),
    ("linter_ignore", re.compile(r"#\s*(?:noqa|type:\s*ignore|pragma:\s*no\s*cover)\b")),
]

ASSERT_RE = re.compile(
    r"^\s*assert\b|\bself\.assert\w*\s*\(|\bpytest\.raises\s*\(|\bassertRaises\s*\("
    r"|\bexpect\s*\(|\bОжидаем\.",
)


def _run_git(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def _file_sha256_fs(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _file_sha256_git(repo: Path, rev: str, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{rev}:{rel_path}"],
        cwd=str(repo),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return _sha256_bytes(proc.stdout)


def _is_git_repo(repo: Path) -> bool:
    proc = _run_git(repo, ["rev-parse", "--is-inside-work-tree"])
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _head_sha(repo: Path) -> str | None:
    proc = _run_git(repo, ["rev-parse", "--short", "HEAD"])
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _parse_z_name_status(raw: str) -> dict[str, str]:
    """Разбирает вывод `git diff --no-renames --name-status -z`."""
    changes: dict[str, str] = {}
    tokens = raw.split("\0")
    i = 0
    while i + 1 < len(tokens):
        status = tokens[i]
        path = tokens[i + 1]
        i += 2
        if status and path:
            changes[path] = status[0]
    return changes


def _collect_changed_files(
    repo: Path,
    base: str | None,
    staged: bool,
) -> dict[str, str]:
    """Возвращает {rel_path: status_code} для изменённых файлов."""
    if staged:
        proc = _run_git(repo, ["diff", "--cached", "--no-renames", "--name-status", "-z"])
        return _parse_z_name_status(proc.stdout) if proc.returncode == 0 else {}

    changes: dict[str, str] = {}
    if base:
        proc = _run_git(repo, ["diff", "--no-renames", "--name-status", "-z", base])
        if proc.returncode == 0:
            changes.update(_parse_z_name_status(proc.stdout))
    else:
        if _head_sha(repo):
            proc = _run_git(repo, ["diff", "--no-renames", "--name-status", "-z", "HEAD"])
            if proc.returncode == 0:
                changes.update(_parse_z_name_status(proc.stdout))
        else:
            proc = _run_git(repo, ["diff", "--cached", "--no-renames", "--name-status", "-z"])
            if proc.returncode == 0:
                changes.update(_parse_z_name_status(proc.stdout))

    # Добавить неотслеживаемые файлы (например, новые тесты)
    untracked = _run_git(repo, ["ls-files", "--others", "--exclude-standard", "-z"])
    if untracked.returncode == 0:
        for rel in untracked.stdout.split("\0"):
            if rel and rel not in changes:
                changes[rel] = "A"

    return changes


def _get_file_diff(repo: Path, rel_path: str, base: str | None, staged: bool, status: str) -> str:
    if status == "A" and not staged:
        # Для нового неотслеживаемого файла сравним содержимое как добавленные строки
        full_path = repo / rel_path
        if full_path.is_file():
            try:
                text = full_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""
            return "\n".join(f"+{line}" for line in text.splitlines())
        return ""

    if staged:
        cmd = ["diff", "--cached", "-U0", "--", rel_path]
    else:
        ref = base or "HEAD"
        cmd = ["diff", "-U0", ref, "--", rel_path]
    proc = _run_git(repo, cmd)
    return proc.stdout if proc.returncode == 0 else ""


def _analyze_test_diff(rel_path: str, diff_text: str, status: str) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    added_asserts = 0
    removed_asserts = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++") or raw_line.startswith("---"):
            continue
        if raw_line.startswith("+"):
            content = raw_line[1:]
            for kind, pattern in SKIP_OR_WEAKEN_PATTERNS:
                if pattern.search(content):
                    signals.append(
                        {
                            "file": rel_path,
                            "severity": "warn",
                            "kind": kind,
                            "detail": content.strip()[:120],
                        }
                    )
            if ASSERT_RE.search(content):
                added_asserts += 1
        elif raw_line.startswith("-"):
            content = raw_line[1:]
            if ASSERT_RE.search(content):
                removed_asserts += 1

    if status == "D":
        signals.append(
            {
                "file": rel_path,
                "severity": "warn",
                "kind": "test_file_deleted",
                "detail": "Удалён тестовый файл",
            }
        )
    elif removed_asserts > 0:
        delta = added_asserts - removed_asserts
        if delta < 0:
            signals.append(
                {
                    "file": rel_path,
                    "severity": "warn",
                    "kind": "assert_count_decreased",
                    "detail": f"assert: -{removed_asserts} / +{added_asserts} (net {delta})",
                }
            )
        else:
            signals.append(
                {
                    "file": rel_path,
                    "severity": "info",
                    "kind": "assert_refactored",
                    "detail": f"assert переписаны без уменьшения: -{removed_asserts} / +{added_asserts}",
                }
            )

    return signals


def evaluate_gate(repo: Path, base: str | None = None, staged: bool = False) -> dict[str, Any]:
    repo = repo.resolve()
    if not _is_git_repo(repo):
        return {
            "git": False,
            "repo": str(repo),
            "head_sha": None,
            "tests_touched": False,
            "rules_touched": False,
            "critical_touched": False,
            "touched_files": [],
            "weakening_signals": [],
            "warn_count": 0,
            "independent_review_recommended": False,
            "review_reasons": [],
        }

    head = _head_sha(repo)
    compare_ref = base or ("HEAD" if head else None)
    changes = _collect_changed_files(repo, base=base, staged=staged)

    test_files: list[dict[str, Any]] = []
    rule_files: list[dict[str, Any]] = []
    critical_files: list[str] = []
    weakening_signals: list[dict[str, Any]] = []

    for rel_path in sorted(changes):
        status = changes[rel_path]
        is_test = bool(TEST_PATH_RE.search(rel_path))
        is_rule = bool(RULE_PATH_RE.search(rel_path))
        is_critical = bool(CRITICAL_PATH_RE.search(rel_path)) and not is_test

        if is_critical:
            critical_files.append(rel_path)

        if is_test or is_rule:
            sha_before = _file_sha256_git(repo, compare_ref, rel_path) if compare_ref else None
            if staged:
                sha_after = _file_sha256_git(repo, "", rel_path)
            else:
                sha_after = _file_sha256_fs(repo / rel_path)
            if is_test:
                test_files.append(
                    {
                        "path": rel_path,
                        "status": status,
                        "kind": "test",
                        "sha256_before": sha_before,
                        "sha256_after": sha_after,
                    }
                )
                diff_text = _get_file_diff(repo, rel_path, base=base, staged=staged, status=status)
                weakening_signals.extend(_analyze_test_diff(rel_path, diff_text, status=status))
            if is_rule:
                rule_files.append(
                    {
                        "path": rel_path,
                        "status": status,
                        "kind": "rule",
                        "sha256_before": sha_before,
                        "sha256_after": sha_after,
                    }
                )

    warns = [s for s in weakening_signals if s["severity"] == "warn"]
    review_reasons: list[str] = []
    if warns:
        review_reasons.append(f"обнаружены признаки ослабления тестов ({len(warns)})")
    if rule_files:
        review_reasons.append(f"изменены правила/конфиги проверок ({len(rule_files)})")
    if critical_files:
        review_reasons.append(f"затронут критичный контур ({len(critical_files)} файл.)")

    return {
        "git": True,
        "repo": str(repo),
        "head_sha": head or "no-commits",
        "base_ref": compare_ref or "empty",
        "staged_only": staged,
        "tests_touched": bool(test_files),
        "rules_touched": bool(rule_files),
        "critical_touched": bool(critical_files),
        "test_files": test_files,
        "rule_files": rule_files,
        "critical_files": critical_files,
        "weakening_signals": weakening_signals,
        "warn_count": len(warns),
        "independent_review_recommended": bool(review_reasons),
        "review_reasons": review_reasons,
    }


def _format_text(result: dict[str, Any]) -> str:
    if not result["git"]:
        return (
            f"Verify Gate: не git ({result['repo']})\n"
            "tests_touched: unknown | rules_touched: unknown\n"
        )

    lines = [
        f"Verify Gate · HEAD={result['head_sha']} (base={result['base_ref']})",
        (
            f"tests_touched: {'yes' if result['tests_touched'] else 'no'} | "
            f"rules_touched: {'yes' if result['rules_touched'] else 'no'} | "
            f"critical_touched: {'yes' if result['critical_touched'] else 'no'}"
        ),
    ]

    if result["test_files"]:
        lines.append("Тесты (SHA-256 before -> after):")
        for item in result["test_files"]:
            before = item["sha256_before"] or "-"
            after = item["sha256_after"] or "-"
            lines.append(f"  - [{item['status']}] {item['path']} ({before} -> {after})")

    if result["rule_files"]:
        lines.append("Правила/конфиги (SHA-256 before -> after):")
        for item in result["rule_files"]:
            before = item["sha256_before"] or "-"
            after = item["sha256_after"] or "-"
            lines.append(f"  - [{item['status']}] {item['path']} ({before} -> {after})")

    if result["weakening_signals"]:
        lines.append("Сигналы по тестам:")
        for sig in result["weakening_signals"]:
            lines.append(
                f"  - [{sig['severity'].upper()}] {sig['file']} ({sig['kind']}): {sig['detail']}"
            )
    elif result["tests_touched"]:
        lines.append("Сигналы по тестам: чисто (ослабления не найдено)")

    rec = "yes" if result["independent_review_recommended"] else "no"
    reasons = "; ".join(result["review_reasons"]) if result["review_reasons"] else "не требуется"
    lines.append(f"independent_review_recommended: {rec} ({reasons})")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Облегчённый гейт верификации (SHA-256 тестов/правил и поиск ослабления проверок)."
    )
    parser.add_argument("--repo", default=".", help="Путь к git-репозиторию (по умолчанию .)")
    parser.add_argument("--base", default=None, help="Базовая ревизия для сравнения (по умолчанию HEAD)")
    parser.add_argument("--staged", action="store_true", help="Проверять только подготовленные (staged) правки")
    parser.add_argument("--json", action="store_true", help="Вывести результат в JSON")
    parser.add_argument("--strict", action="store_true", help="Вернуть код 1 при наличии WARN-сигналов")
    args = parser.parse_args(argv)

    result = evaluate_gate(Path(args.repo), base=args.base, staged=args.staged)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(_format_text(result))

    if args.strict and result["warn_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
