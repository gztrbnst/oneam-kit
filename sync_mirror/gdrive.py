"""Sanitized read-only mirror of personal OneAM vault to Google Drive via rclone."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "adapters") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "adapters"))

from bridge.http_transport import parse_env_file  # noqa: E402
from handoff import config_root, load_config as load_oneam_config  # noqa: E402
from handoff_auto.models import redact_text  # noqa: E402
from rig_client.client import atomic_write_text  # noqa: E402

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def resolve_gdrive_remote(
    *,
    remote: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    base_home = (home or Path.home()).expanduser()
    env_map = env if env is not None else os.environ
    file_env = parse_env_file(base_home / ".config/oneam/sync.env")
    return (
        remote
        or env_map.get("ONEAM_GDRIVE_REMOTE")
        or file_env.get("ONEAM_GDRIVE_REMOTE")
        or ""
    ).strip()


def _collect_personal_sources(
    personal_dir: Path,
    *,
    wiki_paths: Sequence[str] | None = None,
    include_all_wiki: bool = False,
) -> list[tuple[Path, str]]:
    """Collect (source_path, relative_mirror_path) strictly within personal/."""
    personal_resolved = personal_dir.resolve()
    items: list[tuple[Path, str]] = []
    seen: set[str] = set()

    def _add(src: Path, rel: str) -> None:
        resolved = src.resolve()
        if not resolved.is_file() or not _is_within(resolved, personal_resolved):
            return
        if rel not in seen:
            seen.add(rel)
            items.append((resolved, rel))

    index_file = personal_resolved / "index.md"
    if index_file.is_file():
        _add(index_file, "index.md")

    handoffs_dir = personal_resolved / "handoffs"
    if handoffs_dir.is_dir():
        for md_file in sorted(handoffs_dir.glob("*.md")):
            _add(md_file, f"handoffs/{md_file.name}")

    wiki_dir = personal_resolved / "wiki"
    if wiki_dir.is_dir():
        if include_all_wiki:
            for md_file in sorted(wiki_dir.rglob("*.md")):
                rel = md_file.resolve().relative_to(personal_resolved).as_posix()
                _add(md_file, rel)
        elif wiki_paths:
            for raw_rel in wiki_paths:
                cleaned = (raw_rel or "").strip().replace("\\", "/").lstrip("/")
                if not cleaned or "\x00" in cleaned:
                    continue
                if cleaned.startswith("wiki/"):
                    cleaned = cleaned[5:]
                candidate = (wiki_dir / cleaned).resolve()
                if not _is_within(candidate, wiki_dir.resolve()):
                    raise ValueError(f"путь wiki выходит за пределы personal/wiki/: {raw_rel!r}")
                if candidate.is_dir():
                    for md_file in sorted(candidate.rglob("*.md")):
                        rel = md_file.resolve().relative_to(personal_resolved).as_posix()
                        _add(md_file, rel)
                elif candidate.is_file():
                    rel = candidate.relative_to(personal_resolved).as_posix()
                    _add(candidate, rel)

    return items


def build_sanitized_mirror(
    vault_root: Path,
    staging_dir: Path,
    *,
    wiki_paths: Sequence[str] | None = None,
    include_all_wiki: bool = False,
) -> dict[str, Any]:
    """Build a clean, PII/secret-masked mirror of personal/ files in staging_dir."""
    personal_dir = (vault_root.expanduser().resolve() / "personal").resolve()
    if not personal_dir.is_dir():
        raise ValueError(f"каталог personal/ не найден в vault: {personal_dir}")

    sources = _collect_personal_sources(
        personal_dir,
        wiki_paths=wiki_paths,
        include_all_wiki=include_all_wiki,
    )

    staging_resolved = staging_dir.expanduser().resolve()
    staging_resolved.mkdir(parents=True, exist_ok=True)

    written_rels: set[str] = set()
    redacted_files: list[str] = []
    mirrored_files: list[str] = []

    for src_path, rel_path in sources:
        raw_text = src_path.read_text(encoding="utf-8", errors="replace")
        safe_text = redact_text(raw_text)
        if safe_text != raw_text:
            redacted_files.append(rel_path)
        dest_path = staging_resolved / rel_path
        atomic_write_text(dest_path, safe_text)
        written_rels.add(rel_path)
        mirrored_files.append(rel_path)

    # Remove stale files from staging_dir so mirror stays exact.
    for existing in sorted(staging_resolved.rglob("*")):
        if existing.is_file():
            rel = existing.relative_to(staging_resolved).as_posix()
            if rel not in written_rels:
                existing.unlink(missing_ok=True)
    for existing_dir in sorted(staging_resolved.rglob("*"), reverse=True):
        if existing_dir.is_dir():
            try:
                existing_dir.rmdir()
            except OSError:
                pass

    return {
        "ok": True,
        "scope": "personal",
        "staging_dir": str(staging_resolved),
        "files_total": len(mirrored_files),
        "redacted_count": len(redacted_files),
        "redacted_files": redacted_files,
        "files": mirrored_files,
    }


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def sync_to_gdrive(
    *,
    remote: str | None = None,
    vault_root: Path | None = None,
    staging_dir: Path | None = None,
    wiki_paths: Sequence[str] | None = None,
    include_all_wiki: bool = False,
    dry_run: bool = False,
    rclone_bin: str = "rclone",
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Build sanitized personal/ mirror and sync it to Google Drive via rclone."""
    base_home = (home or Path.home()).expanduser()
    resolved_remote = resolve_gdrive_remote(remote=remote, home=base_home, env=env)
    if not resolved_remote:
        raise ValueError(
            "не указан remote для Google Drive; передайте --remote (например, gdrive:OneAM-Mirror) "
            "или задайте ONEAM_GDRIVE_REMOTE в ~/.config/oneam/sync.env"
        )

    if vault_root is None:
        cfg = load_oneam_config(base_home)
        resolved_vault = config_root(cfg, base_home)
    else:
        resolved_vault = vault_root

    exec_runner = runner or _default_runner
    if runner is None and shutil.which(rclone_bin) is None:
        raise RuntimeError(f"утилита {rclone_bin!r} не найдена в PATH")

    temp_ctx = tempfile.TemporaryDirectory(prefix="oneam-gdrive-mirror-") if staging_dir is None else None
    try:
        effective_staging = Path(temp_ctx.name) if temp_ctx is not None else staging_dir
        assert effective_staging is not None
        mirror_report = build_sanitized_mirror(
            resolved_vault,
            effective_staging,
            wiki_paths=wiki_paths,
            include_all_wiki=include_all_wiki,
        )

        cmd = [rclone_bin, "sync", str(effective_staging), resolved_remote]
        if dry_run:
            cmd.append("--dry-run")

        proc = exec_runner(cmd)
        return {
            "ok": proc.returncode == 0,
            "mode": "dry-run" if dry_run else "apply",
            "remote": resolved_remote,
            "returncode": proc.returncode,
            "files_total": mirror_report["files_total"],
            "redacted_count": mirror_report["redacted_count"],
            "redacted_files": mirror_report["redacted_files"],
            "files": mirror_report["files"],
            "stdout": redact_text(proc.stdout.strip())[:2000],
            "stderr": redact_text(proc.stderr.strip())[:2000],
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()
