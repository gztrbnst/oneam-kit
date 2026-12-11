"""Git hook runners and repository policy resolution for OneAM rails."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .checks import (
    check_commit_message,
    check_diff_ai_mentions,
    check_diff_secrets,
    check_eol_bytes,
    check_staged_secret_paths,
)

ZERO_SHA = "0" * 40


@dataclass(frozen=True)
class AiMentionsPolicy:
    enabled: bool = False
    include_extensions: tuple[str, ...] | None = None
    exclude_prefixes: tuple[str, ...] = ()
    check_messages: bool = True


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def git_repo_root(cwd: Path | None = None) -> Path | None:
    res = _run_git(["rev-parse", "--show-toplevel"], cwd or Path.cwd())
    if res.returncode != 0:
        return None
    text = res.stdout.decode("utf-8", errors="replace").strip()
    return Path(text).resolve() if text else None


def git_common_dir(cwd: Path) -> Path | None:
    res = _run_git(["rev-parse", "--git-common-dir"], cwd)
    if res.returncode != 0:
        return None
    raw = res.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = (cwd / path).resolve()
    else:
        path = path.resolve()
    return path


def git_remotes(cwd: Path) -> list[str]:
    res = _run_git(["remote", "-v"], cwd)
    if res.returncode != 0:
        return []
    urls: list[str] = []
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            urls.append(parts[1])
    return urls


def load_rails_config(repo_root: Path | None = None, home: Path | None = None) -> dict:
    home = home or Path.home()
    merged: dict = {}
    global_cfg = home / ".config/oneam/config.json"
    try:
        data = json.loads(global_cfg.read_bytes())
        if isinstance(data, dict) and isinstance(data.get("rails"), dict):
            merged.update(data["rails"])
    except (FileNotFoundError, OSError, ValueError):
        pass

    if repo_root is not None:
        local_cfg = repo_root / ".oneam-rails.json"
        try:
            data = json.loads(local_cfg.read_bytes())
            if isinstance(data, dict):
                sanitized = dict(data)
                # Repo-local config cannot weaken global safety checks
                if merged.get("secrets", True) and sanitized.get("secrets") is False:
                    sanitized.pop("secrets", None)
                if merged.get("eol", True) and sanitized.get("eol") is False:
                    sanitized.pop("eol", None)
                if merged.get("ai_mentions_mode") == "always" and sanitized.get("ai_mentions_mode") == "never":
                    sanitized.pop("ai_mentions_mode", None)
                merged.update(sanitized)
        except (FileNotFoundError, OSError, ValueError):
            pass
    return merged


def _norm_repo_key(path: str | Path) -> str:
    text = str(Path(path).expanduser()).replace("\\", "/").rstrip("/")
    if text.lower().endswith("/.git"):
        text = text[:-5]
    return text.lower()


def resolve_ai_mentions_policy(
    repo_root: Path | None,
    config: dict,
    *,
    extra_remote_url: str | None = None,
) -> AiMentionsPolicy:
    mode = config.get("ai_mentions_mode")
    if mode == "never":
        return AiMentionsPolicy(enabled=False)
    if mode == "always":
        return AiMentionsPolicy(enabled=True)

    remote_patterns = config.get("ai_mentions_remotes", [])
    if isinstance(remote_patterns, list) and remote_patterns:
        urls = list(git_remotes(repo_root)) if repo_root else []
        if extra_remote_url:
            urls.append(extra_remote_url)
        for pattern in remote_patterns:
            if not isinstance(pattern, str) or not pattern:
                continue
            try:
                regex = re.compile(pattern, re.IGNORECASE)
            except re.error:
                continue
            if any(regex.search(url) for url in urls):
                return AiMentionsPolicy(enabled=True)

    repos = config.get("ai_mentions_repos", [])
    if repo_root is not None and isinstance(repos, list) and repos:
        common = git_common_dir(repo_root) or repo_root
        candidates = {_norm_repo_key(repo_root), _norm_repo_key(common)}
        for entry in repos:
            if isinstance(entry, str) and _norm_repo_key(entry) in candidates:
                return AiMentionsPolicy(enabled=True)
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                if _norm_repo_key(entry["path"]) in candidates:
                    exts = entry.get("code_only_extensions")
                    include_exts = tuple(e for e in exts if isinstance(e, str)) if isinstance(exts, list) else None
                    excludes = entry.get("exclude_prefixes", [])
                    exclude_prefixes = tuple(p for p in excludes if isinstance(p, str)) if isinstance(excludes, list) else ()
                    check_msgs = entry.get("check_messages", include_exts is None)
                    return AiMentionsPolicy(
                        enabled=True,
                        include_extensions=include_exts,
                        exclude_prefixes=exclude_prefixes,
                        check_messages=bool(check_msgs),
                    )
    return AiMentionsPolicy(enabled=False)


def staged_files(repo_root: Path) -> list[str]:
    res = _run_git(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"], repo_root)
    if res.returncode != 0:
        return []
    return [p for p in res.stdout.decode("utf-8", errors="replace").split("\x00") if p]


def staged_diff(repo_root: Path) -> str:
    res = _run_git(["diff", "--cached", "--unified=0", "--no-color"], repo_root)
    if res.returncode != 0:
        return ""
    return res.stdout.decode("utf-8", errors="replace")


def git_show_bytes(repo_root: Path, spec: str) -> bytes | None:
    res = _run_git(["show", spec], repo_root)
    if res.returncode != 0:
        return None
    return res.stdout


def _skip_enabled() -> bool:
    return os.environ.get("ONEAM_RAILS_SKIP", "") == "1"


def run_pre_commit(repo_root: Path | None = None, *, home: Path | None = None) -> tuple[int, list[str]]:
    if _skip_enabled():
        return 0, []
    root = repo_root or git_repo_root()
    if root is None:
        return 0, []
    config = load_rails_config(root, home=home)
    files = staged_files(root)
    if not files:
        return 0, []
    diff_text = staged_diff(root)
    issues: list[str] = []

    if config.get("secrets", True):
        allowlist = config.get("secret_allowlist", [])
        if not isinstance(allowlist, list):
            allowlist = []
        issues.extend(check_staged_secret_paths(files, allowlist=allowlist))
        issues.extend(check_diff_secrets(diff_text))

    if config.get("eol", True):
        for rel in files:
            staged_bytes = git_show_bytes(root, f":{rel}")
            if staged_bytes is None:
                continue
            baseline = git_show_bytes(root, f"HEAD:{rel}")
            eol_issue = check_eol_bytes(rel, staged_bytes, baseline_bytes=baseline)
            if eol_issue:
                issues.append(eol_issue)

    policy = resolve_ai_mentions_policy(root, config)
    if policy.enabled:
        issues.extend(
            check_diff_ai_mentions(
                diff_text,
                include_extensions=policy.include_extensions,
                exclude_prefixes=policy.exclude_prefixes,
            )
        )

    return (1 if issues else 0), issues


def run_commit_msg(msg_file: Path, repo_root: Path | None = None, *, home: Path | None = None) -> tuple[int, list[str]]:
    if _skip_enabled():
        return 0, []
    root = repo_root or git_repo_root()
    config = load_rails_config(root, home=home)
    policy = resolve_ai_mentions_policy(root, config)
    if not policy.enabled or not policy.check_messages:
        return 0, []
    try:
        message = msg_file.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        return 1, [f"не удалось прочитать файл сообщения коммита ({msg_file}): {error}"]
    issues = check_commit_message(message)
    return (1 if issues else 0), issues


def run_pre_push(
    remote_name: str | None = None,
    remote_url: str | None = None,
    *,
    stdin_text: str | None = None,
    repo_root: Path | None = None,
    home: Path | None = None,
) -> tuple[int, list[str]]:
    if _skip_enabled():
        return 0, []
    root = repo_root or git_repo_root()
    if root is None:
        return 0, []
    config = load_rails_config(root, home=home)
    policy = resolve_ai_mentions_policy(root, config, extra_remote_url=remote_url)
    if not policy.enabled:
        return 0, []

    if stdin_text is None:
        stdin_text = sys.stdin.read() if not sys.stdin.isatty() else ""
    ranges: list[list[str]] = []
    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        _local_ref, local_sha, _remote_ref, remote_sha = parts[:4]
        if local_sha == ZERO_SHA:
            continue
        if remote_sha == ZERO_SHA:
            ranges.append([local_sha, "--not", "--remotes"])
        else:
            ranges.append([f"{remote_sha}..{local_sha}"])

    if not ranges:
        return 0, []

    issues: list[str] = []
    for rev_args in ranges:
        if policy.check_messages:
            msg_res = _run_git(["log", "--format=%h%x1f%B%x1e", *rev_args], root)
            if msg_res.returncode == 0:
                for record in msg_res.stdout.decode("utf-8", errors="replace").split("\x1e"):
                    record = record.strip()
                    if not record:
                        continue
                    commit_hash, _, body = record.partition("\x1f")
                    for hit in check_commit_message(body):
                        issues.append(f"{commit_hash}: {hit}")
        diff_res = _run_git(["log", "-p", "--unified=0", "--no-color", "--format=%x1d%h", *rev_args], root)
        if diff_res.returncode == 0:
            issues.extend(
                check_diff_ai_mentions(
                    diff_res.stdout.decode("utf-8", errors="replace"),
                    include_extensions=policy.include_extensions,
                    exclude_prefixes=policy.exclude_prefixes,
                )
            )
    return (1 if issues else 0), issues
