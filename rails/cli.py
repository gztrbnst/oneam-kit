"""CLI subcommands for `oneam rails`."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

from .checks import (
    check_command_secrets,
    check_commit_message,
    check_diff_ai_mentions,
    check_diff_secrets,
    check_eol_bytes,
    check_staged_secret_paths,
    fix_eol_file,
    is_secret_path,
)
from .hooks import (
    git_repo_root,
    git_show_bytes,
    load_rails_config,
    run_commit_msg,
    run_pre_commit,
    run_pre_push,
    staged_diff,
    staged_files,
)

HOOK_NAMES = ("commit-msg", "pre-commit", "pre-push")
MANAGED_HOOK_MARKER = "# oneam-rails-managed"


def _repo_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _print_issues(issues: list[str], as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": not issues, "issues": issues}, ensure_ascii=False))
    else:
        for issue in issues:
            print(f"OneAM rails: {issue}", file=sys.stderr)
    return 1 if issues else 0


def cmd_check(args: argparse.Namespace) -> int:
    issues: list[str] = []

    if args.command_text is not None:
        if not args.no_secrets:
            issues.extend(check_command_secrets(args.command_text))

    if args.commit_msg is not None:
        try:
            message = args.commit_msg.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            issues.append(f"не удалось прочитать {args.commit_msg}: {error}")
        else:
            issues.extend(check_commit_message(message))

    if args.staged:
        root = git_repo_root()
        if root is None:
            issues.append("флаг --staged требует запуска внутри Git-репозитория")
        else:
            config = load_rails_config(root)
            allowlist = config.get("secret_allowlist", []) if isinstance(config.get("secret_allowlist"), list) else []
            files = staged_files(root)
            diff_text = staged_diff(root)
            if not args.no_secrets:
                issues.extend(check_staged_secret_paths(files, allowlist=allowlist))
                issues.extend(check_diff_secrets(diff_text))
            if not args.no_eol:
                for rel in files:
                    staged_bytes = git_show_bytes(root, f":{rel}")
                    if staged_bytes is None:
                        continue
                    baseline = git_show_bytes(root, f"HEAD:{rel}")
                    eol_issue = check_eol_bytes(rel, staged_bytes, baseline_bytes=baseline)
                    if eol_issue:
                        issues.append(eol_issue)
            if args.ai_mentions:
                issues.extend(check_diff_ai_mentions(diff_text))

    for raw_path in args.paths:
        path = Path(raw_path)
        if not path.is_file():
            issues.append(f"файл не найден: {path}")
            continue
        if not args.no_secrets and is_secret_path(path):
            issues.append(f"файл похож на файл с секретами: {path}")
        try:
            data = path.read_bytes()
        except OSError as error:
            issues.append(f"не удалось прочитать {path}: {error}")
            continue
        if not args.no_eol:
            eol_issue = check_eol_bytes(path, data)
            if eol_issue:
                issues.append(eol_issue)
        if args.ai_mentions:
            fake_diff = f"diff --git a/{path.name} b/{path.name}\n@@ -0,0 +1,1 @@\n" + "\n".join(
                f"+{line}" for line in data.decode("utf-8", errors="replace").splitlines()
            )
            issues.extend(check_diff_ai_mentions(fake_diff))

    return _print_issues(issues, args.json)


def cmd_eol_fix(args: argparse.Namespace) -> int:
    changed = 0
    for raw_path in args.paths:
        path = Path(raw_path)
        if not path.is_file():
            print(f"OneAM rails: файл не найден: {path}", file=sys.stderr)
            return 1
        did_match, issue = fix_eol_file(path, check_only=args.check)
        if did_match:
            changed += 1
            if args.check:
                print(f"OneAM rails: {issue}", file=sys.stderr)
            else:
                print(f"fixed {path}")
    if args.check and changed:
        return 1
    return 0


def _is_managed_hook(dest: Path, source: Path) -> bool:
    if dest.is_symlink():
        return dest.resolve(strict=False) == source
    if not dest.is_file():
        return False
    try:
        head = dest.read_bytes()[:256].decode("utf-8", errors="ignore")
    except OSError:
        return False
    return MANAGED_HOOK_MARKER in head.splitlines()[:3]


def _render_hook_wrapper(source: Path) -> str:
    oneam_bin = (_repo_dir() / "bin" / "oneam").resolve().as_posix()
    source_posix = source.resolve().as_posix()
    return (
        "#!/bin/sh\n"
        f"{MANAGED_HOOK_MARKER}\n"
        f"ONEAM_BIN={shlex.quote(oneam_bin)}\n"
        "export ONEAM_BIN\n"
        f"exec sh {shlex.quote(source_posix)} \"$@\"\n"
    )


def _write_hook_wrapper(dest: Path, source: Path) -> None:
    content = _render_hook_wrapper(source)
    dest.write_bytes(content.encode("utf-8"))
    try:
        dest.chmod(0o755)
    except OSError:
        pass


def _install_hook_links(source_dir: Path, target_dir: Path, *, force: bool) -> int:
    target_dir.mkdir(parents=True, exist_ok=True)
    skipped = 0
    for name in HOOK_NAMES:
        source = (source_dir / name).resolve()
        dest = target_dir / name
        owned = _is_managed_hook(dest, source)
        if owned:
            if dest.is_symlink():
                continue
            _write_hook_wrapper(dest, source)
            continue
        if dest.exists() or dest.is_symlink():
            if not force:
                print(f"OneAM rails: сохранён существующий хук {dest} (используй --force для замены)", file=sys.stderr)
                skipped += 1
                continue
            dest.unlink()
        try:
            dest.symlink_to(source)
        except OSError:
            _write_hook_wrapper(dest, source)
    return skipped


def cmd_install(args: argparse.Namespace) -> int:
    source_dir = _repo_dir() / "rails/git-hooks"
    if args.global_install:
        target_dir = Path.home() / ".config/oneam/git-hooks"
        _install_hook_links(source_dir, target_dir, force=args.force)
        res = subprocess.run(
            ["git", "config", "--global", "core.hooksPath", str(target_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            print(f"OneAM rails: не удалось настроить core.hooksPath ({err})", file=sys.stderr)
            return 1
        print(f"OneAM rails: установлены глобальные Git-хуки в {target_dir}")
        return 0

    repo_path = args.repo.expanduser().resolve() if args.repo else Path.cwd().resolve()
    root = git_repo_root(repo_path)
    if root is None:
        print(f"OneAM rails: каталог не является Git-репозиторием ({repo_path})", file=sys.stderr)
        return 1
    git_dir_res = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if git_dir_res.returncode != 0:
        print("OneAM rails: не удалось определить каталог .git", file=sys.stderr)
        return 1
    git_dir = Path(git_dir_res.stdout.decode("utf-8", errors="replace").strip())
    if not git_dir.is_absolute():
        git_dir = (root / git_dir).resolve()
    target_dir = git_dir / "hooks"
    skipped = _install_hook_links(source_dir, target_dir, force=args.force)
    if skipped and not args.force:
        return 1
    print(f"OneAM rails: установлены Git-хуки в {target_dir}")
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    name = args.hook_name
    extra = args.hook_args
    if name == "pre-commit":
        code, issues = run_pre_commit()
    elif name == "commit-msg":
        if not extra:
            print("OneAM rails: commit-msg требует путь к файлу сообщения", file=sys.stderr)
            return 1
        code, issues = run_commit_msg(Path(extra[0]))
    elif name == "pre-push":
        remote = extra[0] if len(extra) >= 1 else None
        url = extra[1] if len(extra) >= 2 else None
        code, issues = run_pre_push(remote, url)
    else:
        print(f"OneAM rails: неизвестный хук {name}", file=sys.stderr)
        return 1

    for issue in issues:
        print(f"OneAM rails ({name}): {issue}", file=sys.stderr)
    return code


def register_rails_subparser(subparsers: argparse._SubParsersAction) -> None:
    rails_parser = subparsers.add_parser("rails", help="платформо-независимые проверки и Git-хуки")
    rails_sub = rails_parser.add_subparsers(dest="rails_command", required=True)

    check_p = rails_sub.add_parser("check", help="проверить staged-изменения, файлы, сообщение или команду")
    check_p.add_argument("paths", nargs="*", help="файлы для проверки")
    check_p.add_argument("--staged", action="store_true", help="проверить git staged-изменения")
    check_p.add_argument("--commit-msg", type=Path, help="проверить файл сообщения коммита")
    check_p.add_argument("--command", dest="command_text", help="проверить shell-команду на утечку секретов")
    check_p.add_argument("--ai-mentions", action="store_true", help="проверить упоминания ИИ")
    check_p.add_argument("--no-secrets", action="store_true", help="пропустить проверку секретов")
    check_p.add_argument("--no-eol", action="store_true", help="пропустить проверку EOL/BOM")
    check_p.add_argument("--json", action="store_true", help="вывести результат в JSON")
    check_p.set_defaults(run=cmd_check)

    eol_p = rails_sub.add_parser("eol-fix", help="проверить или исправить EOL и BOM в файлах")
    eol_p.add_argument("--check", action="store_true", help="только проверить без перезаписи")
    eol_p.add_argument("paths", nargs="+", help="файлы для обработки")
    eol_p.set_defaults(run=cmd_eol_fix)

    install_p = rails_sub.add_parser("install", help="установить Git-хуки в репозиторий или глобально")
    target_group = install_p.add_mutually_exclusive_group()
    target_group.add_argument("--repo", type=Path, help="путь к Git-репозиторию (по умолчанию текущий)")
    target_group.add_argument("--global", dest="global_install", action="store_true",
                              help="настроить глобальный core.hooksPath в ~/.config/oneam/git-hooks")
    install_p.add_argument("--force", action="store_true", help="перезаписать существующие хуки")
    install_p.set_defaults(run=cmd_install)

    hook_p = rails_sub.add_parser("hook", help="точка входа для Git-хуков")
    hook_p.add_argument("hook_name", choices=HOOK_NAMES)
    hook_p.add_argument("hook_args", nargs=argparse.REMAINDER)
    hook_p.set_defaults(run=cmd_hook)
