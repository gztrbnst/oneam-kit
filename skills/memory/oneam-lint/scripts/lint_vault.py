#!/usr/bin/env python3
"""Check a OneAM vault without changing it."""

import argparse
import fnmatch
import json
import os
import re
import stat
import time
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import unquote

SCOPES = ("personal", "work")
SECONDS_PER_DAY = 86400
REQUIRED_FIELDS = {"verified", "scope", "tags"}
SECRET = re.compile(
    rb"-----BEGIN (?:[^-\r\n]+ )?PRIVATE KEY-----"
    rb"|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"
    rb"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
    rb"|\bAKIA[0-9A-Z]{16}\b"
    rb"|Bearer [A-Za-z0-9._-]{20,}"
)
LINK = re.compile(
    r'(?<![!\\])\[(?:\\.|[^\]\\])*\]\(\s*'
    r'(?:<(?P<angle>[^>]+)>|(?P<bare>(?:\\.|[^\s()\\]|\([^()\s]*\))+))'
    r'''(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)'''
)
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
INLINE_CODE = re.compile(r"(?<!\x60)(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)")
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)


def load_config(home):
    try:
        config = json.loads((home / ".config/oneam/config.json").read_bytes())
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError):
        return {}


def positive_int(config, key, default):
    value = config.get(key)
    return value if type(value) is int and value > 0 else default


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def relative_links(content):
    lines = COMMENT.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), content).splitlines()
    fence = None
    for number, line in enumerate(lines, start=1):
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        for match in LINK.finditer(INLINE_CODE.sub(" ", line)):
            target = match["angle"] or match["bare"]
            if not EXTERNAL.match(target) and not target.startswith("/"):
                target = re.split(r"(?<!\\)#", target, maxsplit=1)[0]
                if target:
                    yield number, unquote(re.sub(r"\\([()#<> ])", r"\1", target))


def frontmatter(lines):
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() in {"---", "..."}:
            return fields
        field = re.match(r"^([a-zA-Z_][\w-]*):(?:\s+(.*)|$)", line)
        if field:
            fields[field[1]] = field[2] or ""
    return {}


def check_frontmatter(path, content, stale_days, report):
    fields = frontmatter(content.splitlines())
    missing = REQUIRED_FIELDS - fields.keys()
    if missing:
        report("missing_frontmatter", path, fields=sorted(missing))
    if "verified" not in fields:
        return
    value = fields["verified"].split("#", 1)[0].strip().strip("'\"")
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        verified = date.fromisoformat(value)
    except ValueError:
        report("invalid_verified", path)
        return
    if (date.today() - verified).days > stale_days:
        report("stale_page", path)


def walk_files(directory, report, exclude=()):
    def on_error(error):
        report("read_error", Path(error.filename or directory))

    for parent, directories, files in os.walk(directory, onerror=on_error):
        if Path(parent) == directory:
            directories[:] = [name for name in directories if name not in exclude]
        directories.sort()
        for name in sorted(files):
            path = Path(parent) / name
            try:
                info = path.lstat()
            except OSError:
                report("read_error", path)
                continue
            if stat.S_ISREG(info.st_mode):
                yield path, info


def check_secrets(path, report):
    try:
        with path.open("rb") as source:
            for number, line in enumerate(source, start=1):
                if SECRET.search(line):
                    report("possible_secret", path, line=number)
    except OSError:
        report("read_error", path)


def check_pages(index, paths, pages, stale_days, report):
    graph = {}
    for path in sorted(paths):
        try:
            content = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            report("read_error", path)
            continue
        if path in pages:
            check_frontmatter(path, content, stale_days, report)

        links = graph[path] = set()
        for number, target in relative_links(content):
            try:
                destination = (path.parent / target).resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                report("broken_link", path, line=number)
                continue
            if destination in pages:
                links.add(destination)

    visited = set()
    pending = [index]
    while pending:
        path = pending.pop()
        if path not in visited:
            visited.add(path)
            pending.extend(graph.get(path, ()))
    for path in sorted(pages - visited):
        report("orphan_page", path)


def check_files(files, report):
    for path, info in files:
        if fnmatch.fnmatchcase(path.name, "*.sync-conflict-*"):
            report("sync_conflict", path)
        check_secrets(path, report)
        yield path, info


def check_scope(directory, max_age, max_bytes, stale_days, report):
    pages = set()
    index = directory / "index.md"
    has_index = False
    now = time.time()
    for path, info in check_files(walk_files(directory, report), report):
        if path == index:
            has_index = True
        if path.suffix != ".md":
            continue
        parts = path.relative_to(directory).parts
        if parts[0] == "wiki" and len(parts) >= 2:
            pages.add(path)
        if parts[0] == "handoffs" and len(parts) == 2:
            if now - info.st_mtime > max_age * SECONDS_PER_DAY:
                report("stale_handoff", path)
            if info.st_size > max_bytes:
                report("oversized_handoff", path)
    if not has_index:
        report("read_error", index)
    check_pages(index, pages | {index} if has_index else pages, pages, stale_days, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--scope", choices=(*SCOPES, "all"), default="all")
    parser.add_argument("--stale-days", type=nonnegative_int, default=30)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-fail", action="store_true")
    args = parser.parse_args()
    home = Path.home()
    config = load_config(home)
    root_value = config.get("root")
    configured_root = Path(root_value) if isinstance(root_value, str) and root_value else home / "OneAM"
    root = (args.root or configured_root).expanduser().resolve()
    max_age = positive_int(config, "handoff_max_age_days", 7)
    max_bytes = positive_int(config, "handoff_max_bytes", 8000)
    issues = defaultdict(list)

    def report(check, path, **details):
        issues[check].append({"path": path.relative_to(root).as_posix(), **details})

    scopes = SCOPES if args.scope == "all" else (args.scope,)
    if not root.is_dir():
        report("read_error", root)
    else:
        if args.scope == "all":
            for _ in check_files(walk_files(root, report, exclude=SCOPES), report):
                pass
        directories = [root / scope for scope in scopes if (root / scope).exists() or (root / scope).is_symlink()]
        if not directories:
            report("read_error", root if args.scope == "all" else root / args.scope)
        for directory in directories:
            if directory.is_symlink() or not directory.is_dir():
                report("read_error", directory)
                continue
            check_scope(directory, max_age, max_bytes, args.stale_days, report)

    if args.json:
        print(json.dumps(issues, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        for check, entries in sorted(issues.items()):
            for issue in entries:
                location = issue["path"]
                if "line" in issue:
                    location += f':{issue["line"]}'
                if check == "possible_secret":
                    print(location)
                    continue
                details = ", ".join(issue.get("fields", ()))
                print(f"{location}: {check}" + (f" ({details})" if details else ""))
        if not issues:
            print("OneAM: no issues found.")
    return int(bool(issues) and not args.no_fail)


if __name__ == "__main__":
    raise SystemExit(main())
