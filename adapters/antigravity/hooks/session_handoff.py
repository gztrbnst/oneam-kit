#!/usr/bin/env python3
"""Inject a project handoff and open issues when an Antigravity session starts."""

import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from handoff import config_root, load_config, resolve_session_context, wiki_navigation


def workspace_for(payload):
    paths = payload.get("workspacePaths")
    roots = [Path(p).resolve() for p in paths if isinstance(p, str) and p] if isinstance(paths, list) else []
    if roots:
        for key in ("workspace_path", "cwd"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                active = Path(value).resolve()
                if any(active.is_relative_to(base) for base in roots):
                    return active
        return roots[0] if len(set(roots)) == 1 else None
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return Path(cwd)
    workspace_path = payload.get("workspace_path")
    return Path(workspace_path) if isinstance(workspace_path, str) and workspace_path else Path.cwd()


def find_handoff(payload):
    workspace = workspace_for(payload)
    if workspace is None:
        home = Path.home()
        config = load_config(home)
        message = wiki_navigation(None, config, config_root(config, home)) or ""
        message += "\nНесколько папок без активного проекта. Перед работой выполни oneam context --json в каталоге задачи."
    else:
        fresh, notice, issues = resolve_session_context(workspace)
        message = "\n\n".join(part for part in (notice, fresh, issues) if part)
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
