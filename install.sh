#!/usr/bin/env bash
set -euo pipefail

repo_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec python3 - "$repo_dir" "$@" <<'PY'
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

MODULES = ("memory", "kit", "hq")
_SYMLINK_FALLBACK_WARNED = False


def _warn_symlink_fallback():
    global _SYMLINK_FALLBACK_WARNED
    if not _SYMLINK_FALLBACK_WARNED:
        print("OneAM: симлинки недоступны, использовано копирование", file=sys.stderr)
        _SYMLINK_FALLBACK_WARNED = True


def _force_no_symlinks():
    return os.environ.get("ONEAM_INSTALL_NO_SYMLINKS", "").strip().lower() in {"1", "true", "yes"}


def _copy_fallback(source, destination):
    _warn_symlink_fallback()
    if source.is_dir():
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            else:
                shutil.rmtree(destination)
        shutil.copytree(source, destination)
        return
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / destination.name
        shutil.copy2(source, staged)
        os.replace(staged, destination)


def copy_new_file(source, destination):
    with source.open("rb") as original:
        try:
            copy = destination.open("xb")
        except FileExistsError:
            return
        with copy:
            shutil.copyfileobj(original, copy)
        shutil.copystat(source, destination)


def init_vault(root, repo, home):
    template = repo / "template"
    for scope in ("personal", "work"):
        for source in sorted(template.rglob("*")):
            destination = root / scope / source.relative_to(template)
            if source.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                copy_new_file(source, destination)

    config_path = home / ".config/oneam/config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "root": str(root),
        "default_scope": "personal",
        "handoff_max_age_days": 7,
        "handoff_max_bytes": 8000,
    }
    try:
        config_file = config_path.open("x", encoding="utf-8")
    except FileExistsError:
        return
    with config_file:
        json.dump(config, config_file, ensure_ascii=False, indent=2)
        config_file.write("\n")


def install_link(source, destination):
    if destination.is_symlink():
        if destination.resolve(strict=False) == source.resolve():
            return
        destination.unlink()
    if _force_no_symlinks():
        _copy_fallback(source, destination)
        return
    try:
        destination.symlink_to(source, target_is_directory=source.is_dir())
    except OSError as error:
        if os.name == "nt" or getattr(error, "winerror", None) == 1314 or isinstance(error, PermissionError):
            _copy_fallback(source, destination)
            return
        raise


def module_skills(repo, module):
    return [skill.parent for skill in sorted((repo / "skills" / module).glob("*/SKILL.md"))]


def install_skills(repo, directory, selected, preserve_existing=False, backup_root=None):
    directory.mkdir(parents=True, exist_ok=True)
    for module in MODULES:
        for source in module_skills(repo, module):
            destination = directory / source.name
            owned = destination.is_symlink() and destination.resolve() == source.resolve()
            if module not in selected:
                if owned:
                    destination.unlink()
                continue
            if owned:
                continue
            if preserve_existing and (destination.is_symlink() or destination.exists()):
                print(f"OneAM: сохранён существующий навык {source.name}", file=sys.stderr)
                continue
            if not destination.is_symlink() and destination.exists():
                backups = backup_root or directory.parent / ".backup/skills"
                backups.mkdir(parents=True, exist_ok=True)
                backup = backups / source.name
                if backup.exists() or backup.is_symlink():
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    backup = backups / f"{source.name}-{stamp}"
                destination.rename(backup)
            install_link(source, destination)


def install_bins(repo, home, selected):
    directory = home / ".local/bin"
    for source in sorted((repo / "bin").iterdir()):
        if not source.is_file():
            continue
        destination = directory / source.name
        owned = destination.is_symlink() and destination.resolve() == source.resolve()
        if source.name != "oneam" and "hq" not in selected:
            if owned:
                destination.unlink()
            continue
        if owned:
            continue
        directory.mkdir(parents=True, exist_ok=True)
        if not destination.is_symlink() and destination.is_file():
            backups = home / ".config/oneam/backups"
            backups.mkdir(parents=True, exist_ok=True)
            copy_new_file(destination, backups / f"{source.name}.bak")
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            link = Path(temp) / source.name
            if _force_no_symlinks():
                _warn_symlink_fallback()
                shutil.copy2(source, link)
            else:
                try:
                    link.symlink_to(source)
                except OSError as error:
                    if os.name == "nt" or getattr(error, "winerror", None) == 1314 or isinstance(error, PermissionError):
                        _warn_symlink_fallback()
                        shutil.copy2(source, link)
                    else:
                        raise
            os.replace(link, destination)


def install_rails(repo, home):
    source_dir = repo / "rails/git-hooks"
    target_dir = home / ".config/oneam/git-hooks"
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in ("commit-msg", "pre-commit", "pre-push"):
        source = (source_dir / name).resolve()
        destination = target_dir / name
        owned = destination.is_symlink() and destination.resolve(strict=False) == source
        if owned:
            continue
        if destination.exists() or destination.is_symlink():
            print(f"OneAM: сохранён существующий хук {name}", file=sys.stderr)
            continue
        install_link(source, destination)
    print(f"OneAM rails: хуки установлены в {target_dir}")
    print("Включить в репозитории: oneam rails install --repo <path> (или --global)")


def install_antigravity(repo, home, selected):
    adapter = repo / "adapters/antigravity"
    gemini = home / ".gemini/config"
    plugin = gemini / "plugins/oneam"
    (plugin / "hooks").mkdir(parents=True, exist_ok=True)
    for name in ("plugin.json", "hooks.json"):
        dest = plugin / name
        if dest.is_symlink():
            dest.unlink()
        shutil.copy2(adapter / name, dest)
    install_link(adapter / "hooks/session_handoff.py", plugin / "hooks/session_handoff.py")

    install_skills(repo, plugin / "skills", selected, backup_root=plugin / ".backup/skills")
    version_file = repo / "VERSION"
    version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else "0.2.0"
    print(f"OneAM v{version}: Antigravity")


def main():
    repo = Path(sys.argv[1])
    parser = argparse.ArgumentParser(description="Install OneAM and optionally initialize a vault.")
    modules = parser.add_mutually_exclusive_group()
    modules.add_argument("--memory", dest="modules", action="store_const", const=("memory",))
    modules.add_argument("--kit", dest="modules", action="store_const", const=("kit",))
    modules.add_argument("--hq", dest="modules", action="store_const", const=("hq",))
    modules.add_argument("--all", dest="modules", action="store_const", const=MODULES)
    parser.set_defaults(modules=("memory",))
    parser.add_argument("--target", choices=("antigravity", "claude", "codex", "hermes", "opencode", "1c-naparnik"),
                        default="antigravity")
    parser.add_argument("--hermes-profile", metavar="NAME", help="профиль для --target hermes")
    parser.add_argument("--init-vault", metavar="PATH", type=Path)
    parser.add_argument("--rails", action="store_true", help="установить Git-хуки rails в ~/.config/oneam/git-hooks")
    args = parser.parse_args(sys.argv[2:])
    if args.hermes_profile is not None and not re.fullmatch(r"[a-zA-Z0-9_-]+", args.hermes_profile):
        parser.error("--hermes-profile: имя профиля должно соответствовать [a-zA-Z0-9_-]+")
    home = Path.home()

    if args.init_vault is not None:
        init_vault(args.init_vault.expanduser().resolve(), repo, home)

    if args.target == "antigravity":
        install_antigravity(repo, home, args.modules)
    elif args.target == "claude":
        claude = home / ".claude"
        adapter = repo / "adapters/claude-code"
        install_skills(repo, claude / "skills", args.modules, preserve_existing=True)
        hook_dir = claude / "oneam"
        hook_dir.mkdir(parents=True, exist_ok=True)
        install_link(adapter / "hooks/session_handoff.py", hook_dir / "session_handoff.py")
        print(adapter / "hooks.snippet.json")
    elif args.target == "codex":
        codex = home / ".codex"
        adapter = repo / "adapters/codex"
        install_skills(repo, codex / "skills", args.modules, preserve_existing=True)
        hook_dir = codex / "oneam"
        hook_dir.mkdir(parents=True, exist_ok=True)
        install_link(adapter / "hooks/session_handoff.py", hook_dir / "session_handoff.py")
        print(adapter / "AGENTS.snippet.md")
        print(adapter / "hooks.snippet.json")
    elif args.target == "hermes":
        hermes = home / ".hermes"
        if args.hermes_profile is not None:
            hermes = hermes / "profiles" / args.hermes_profile
        install_skills(repo, hermes / "skills", args.modules, preserve_existing=True)
        adapter = repo / "adapters/hermes"
        print(adapter / "README.md")
        print(adapter / "SOUL.snippet.md")
    elif args.target == "opencode":
        opencode = home / ".config/opencode"
        install_skills(repo, opencode / "skills", args.modules, preserve_existing=True)
        adapter = repo / "adapters/opencode"
        print(adapter / "README.md")
        print(adapter / "AGENTS.snippet.md")
    else:
        adapter = repo / "adapters/1c-naparnik"
        print(adapter / "instructions.md")
        print(adapter / "README.md")
        for module in args.modules:
            for skill in module_skills(repo, module):
                print(skill)

    if args.target in ("antigravity", "claude", "codex", "hermes", "opencode"):
        install_bins(repo, home, args.modules)

    if args.rails:
        install_rails(repo, home)


if __name__ == "__main__":
    try:
        main()
    except OSError as error:
        raise SystemExit(f"OneAM: ошибка файловой системы ({error.strerror})") from None
PY
