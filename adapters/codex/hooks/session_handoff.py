#!/usr/bin/env python3
"""Inject a project handoff and open issues when a Codex session starts."""

import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from handoff import resolve_session_context


def main():
    result = {}
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            cwd = payload.get("cwd")
            workspace = Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()
            fresh, notice, issues = resolve_session_context(workspace)
            warn = notice if notice and (notice.startswith("OneAM · ") or "Handoff " in notice) else None
            context = "\n\n".join(part for part in (warn, fresh, issues) if part)
            if context:
                result = {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": context,
                    }
                }
    except (OSError, ValueError):
        pass
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
