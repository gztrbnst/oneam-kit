#!/usr/bin/env python3
"""Inject a project handoff and open issues when an Antigravity session starts."""

import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from handoff import resolve_session_context


def workspace_for(payload):
    paths = payload.get("workspacePaths")
    first = paths[0] if isinstance(paths, list) and paths else None
    if isinstance(first, str) and first:
        return Path(first)
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return Path(cwd)
    workspace_path = payload.get("workspace_path")
    return Path(workspace_path) if isinstance(workspace_path, str) and workspace_path else Path.cwd()


def find_handoff(payload):
    fresh, notice, issues = resolve_session_context(workspace_for(payload))
    message = "\n\n".join(part for part in (fresh or notice, issues) if part)
    return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]} if message else {}


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = find_handoff(payload) if isinstance(payload, dict) else {}
    except Exception:
        result = {}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
