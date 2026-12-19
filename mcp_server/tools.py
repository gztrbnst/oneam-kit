"""MCP tool definitions and execution for OneAM web-chat integration."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "adapters") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "adapters"))

from bridge.client import open_bridge  # noqa: E402
from bridge.store import (  # noqa: E402
    BridgeError,
    load_known_agents,
    resolve_agent_id,
)
from handoff import config_root, load_config as load_oneam_config  # noqa: E402
from handoff_auto.adapters.push import (  # noqa: E402
    default_inbox_dir,
    submit_handoff_delta,
    validate_project_slug,
)
from handoff_auto.core import run_auto_handoff  # noqa: E402
from handoff_auto.models import redact_text  # noqa: E402
from kanban.config import KanbanError, load_config as load_kanban_config  # noqa: E402
from kanban.vikunja import create_provider as create_kanban_provider  # noqa: E402

MAX_WIKI_READ_CHARS = 32_000
MAX_INDEX_CHARS = 4_000
MAX_SEARCH_LIMIT = 25
DEFAULT_SEARCH_LIMIT = 10
MAX_BRIDGE_INBOX_LIMIT = 50
DEFAULT_BRIDGE_INBOX_LIMIT = 10
VALID_VERIFY_STATUSES = ("in_progress", "needs_research", "verified", "done")


class McpToolError(Exception):
    """Controlled tool-level error returned to the MCP client with isError=true."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class McpVaultContext:
    """Resolved personal-only vault and runtime dependencies for MCP tools."""

    home: Path
    vault_root: Path
    personal_dir: Path
    inbox_dir: Path
    bridge_db: Path | None
    env: Mapping[str, str]
    kanban_factory: Callable[[], Any] | None = None
    handoff_merger: Callable[[str], dict[str, Any]] | None = None

    @classmethod
    def from_environment(
        cls,
        *,
        home: Path | None = None,
        vault_root: Path | None = None,
        inbox_dir: Path | None = None,
        bridge_db: Path | None = None,
        env: Mapping[str, str] | None = None,
        kanban_factory: Callable[[], Any] | None = None,
        handoff_merger: Callable[[str], dict[str, Any]] | None = None,
    ) -> "McpVaultContext":
        base_home = (home or Path.home()).expanduser()
        env_map = env if env is not None else os.environ
        if vault_root is not None:
            resolved_root = vault_root.expanduser().resolve()
        else:
            cfg = load_oneam_config(base_home)
            resolved_root = config_root(cfg, base_home).expanduser().resolve()
        # Hard invariant: external web-chat MCP is strictly restricted to `personal` scope.
        personal_dir = (resolved_root / "personal").resolve()
        resolved_inbox = (
            inbox_dir.expanduser()
            if inbox_dir is not None
            else default_inbox_dir(home=base_home, env=env_map)
        )
        return cls(
            home=base_home,
            vault_root=resolved_root,
            personal_dir=personal_dir,
            inbox_dir=resolved_inbox,
            bridge_db=bridge_db.expanduser() if bridge_db is not None else None,
            env=env_map,
            kanban_factory=kanban_factory,
            handoff_merger=handoff_merger,
        )


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _resolve_personal_file(base_dir: Path, raw_rel: str) -> Path:
    cleaned = (raw_rel or "").strip().replace("\\", "/").lstrip("/")
    if not cleaned or "\x00" in cleaned:
        raise McpToolError("invalid-path", "путь не может быть пустым")
    if cleaned.startswith("wiki/"):
        cleaned = cleaned[5:]
    candidate = (base_dir / cleaned).resolve()
    base_resolved = base_dir.resolve()
    if not _is_within(candidate, base_resolved) or candidate == base_resolved:
        raise McpToolError("path-forbidden", "доступ разрешён только к файлам внутри personal/wiki/")
    return candidate


def _extract_heading(text: str, fallback: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            if title:
                return redact_text(title)[:120]
    return fallback


def _list_kanban_tasks_safe(ctx: McpVaultContext, project: str) -> tuple[list[dict[str, Any]], str | None]:
    try:
        if ctx.kanban_factory is not None:
            provider = ctx.kanban_factory()
        else:
            cfg = load_kanban_config(home=ctx.home, env=ctx.env)
            if not cfg.base_url or not cfg.token:
                return [], None
            provider = create_kanban_provider(cfg)
        tasks = provider.list_tasks(project, done=False, limit=20)
    except Exception as exc:
        return [], f"kanban unavailable: {redact_text(str(exc))[:160]}"

    result: list[dict[str, Any]] = []
    for task in tasks[:20]:
        raw = task.to_dict() if hasattr(task, "to_dict") else dict(task)
        result.append(
            {
                "id": raw.get("id"),
                "title": redact_text(str(raw.get("title") or "")),
                "priority": raw.get("priority", 0),
                "labels": [redact_text(str(lbl)) for lbl in (raw.get("labels") or [])],
            }
        )
    return result, None


def tool_get_context(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    raw_project = str(args.get("project") or "").strip()
    try:
        slug = validate_project_slug(raw_project)
    except ValueError as exc:
        raise McpToolError("invalid-project", str(exc)) from exc

    include_tasks = bool(args.get("include_tasks", True))
    include_roster = bool(args.get("include_roster", True))

    handoffs_dir = (ctx.personal_dir / "handoffs").resolve()
    handoff_path = (handoffs_dir / f"{slug}.md").resolve()
    if not _is_within(handoff_path, handoffs_dir):
        raise McpToolError("path-forbidden", "некорректный путь handoff")

    handoff_text: str | None = None
    if handoff_path.is_file():
        handoff_text = redact_text(handoff_path.read_text(encoding="utf-8", errors="replace"))

    index_path = (ctx.personal_dir / "index.md").resolve()
    index_text: str | None = None
    if _is_within(index_path, ctx.personal_dir) and index_path.is_file():
        raw_index = redact_text(index_path.read_text(encoding="utf-8", errors="replace"))
        index_text = raw_index[:MAX_INDEX_CHARS]

    roster_text: str | None = None
    if include_roster:
        roster_path = (ctx.personal_dir / "wiki/ecosystem/fleet-roster.md").resolve()
        if _is_within(roster_path, ctx.personal_dir) and roster_path.is_file():
            raw_roster = redact_text(roster_path.read_text(encoding="utf-8", errors="replace"))
            roster_text = raw_roster[:MAX_INDEX_CHARS]

    tasks: list[dict[str, Any]] = []
    tasks_warning: str | None = None
    if include_tasks:
        tasks, tasks_warning = _list_kanban_tasks_safe(ctx, slug)

    payload: dict[str, Any] = {
        "ok": True,
        "scope": "personal",
        "project": slug,
        "handoff_found": handoff_text is not None,
        "handoff": handoff_text or "",
        "index": index_text or "",
        "open_tasks": tasks,
    }
    if roster_text:
        payload["fleet_roster"] = roster_text
    if tasks_warning:
        payload["tasks_warning"] = tasks_warning
    return payload


def tool_read_wiki(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    raw_path = str(args.get("path") or "").strip()
    wiki_dir = (ctx.personal_dir / "wiki").resolve()
    target = _resolve_personal_file(wiki_dir, raw_path)
    if not target.is_file():
        raise McpToolError("not-found", f"страница не найдена: {raw_path}")

    raw_text = target.read_text(encoding="utf-8", errors="replace")
    redacted = redact_text(raw_text)
    truncated = len(redacted) > MAX_WIKI_READ_CHARS
    if truncated:
        redacted = redacted[:MAX_WIKI_READ_CHARS]

    rel_display = target.relative_to(ctx.personal_dir).as_posix()
    return {
        "ok": True,
        "scope": "personal",
        "path": rel_display,
        "title": _extract_heading(redacted, target.stem),
        "content": redacted,
        "truncated": truncated,
    }


def tool_search_wiki(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    raw_query = str(args.get("query") or "").strip()
    if not raw_query:
        raise McpToolError("invalid-query", "query не может быть пустым")
    raw_limit = args.get("limit", DEFAULT_SEARCH_LIMIT)
    try:
        limit = max(1, min(MAX_SEARCH_LIMIT, int(raw_limit)))
    except (TypeError, ValueError) as exc:
        raise McpToolError("invalid-limit", "limit должен быть целым числом") from exc

    tokens = [tok.lower() for tok in re.findall(r"[^\s]+", raw_query) if tok]
    if not tokens:
        raise McpToolError("invalid-query", "query не содержит поисковых слов")

    search_roots = [
        ctx.personal_dir / "wiki",
        ctx.personal_dir / "handoffs",
    ]
    matches: list[dict[str, Any]] = []
    personal_resolved = ctx.personal_dir.resolve()

    for root in search_roots:
        if not root.is_dir():
            continue
        for md_path in sorted(root.rglob("*.md")):
            if not md_path.is_file():
                continue
            resolved = md_path.resolve()
            if not _is_within(resolved, personal_resolved):
                continue
            try:
                raw_text = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            safe_text = redact_text(raw_text)
            lower_text = safe_text.lower()
            rel_path = resolved.relative_to(personal_resolved).as_posix()
            lower_rel = rel_path.lower()

            score = 0
            first_pos: int | None = None
            for tok in tokens:
                hits = lower_text.count(tok)
                if tok in lower_rel:
                    hits += 3
                if hits > 0:
                    score += hits
                    pos = lower_text.find(tok)
                    if pos >= 0 and (first_pos is None or pos < first_pos):
                        first_pos = pos

            if score <= 0:
                continue

            if first_pos is not None:
                start = max(0, first_pos - 80)
                end = min(len(safe_text), first_pos + 180)
                snippet = " ".join(safe_text[start:end].split())
            else:
                snippet = " ".join(safe_text[:220].split())

            matches.append(
                {
                    "path": rel_path,
                    "title": _extract_heading(safe_text, resolved.stem),
                    "score": score,
                    "snippet": snippet,
                }
            )

    matches.sort(key=lambda item: (-item["score"], item["path"]))
    return {
        "ok": True,
        "scope": "personal",
        "query": redact_text(raw_query),
        "total_matches": len(matches),
        "results": matches[:limit],
    }


def tool_submit_handoff_delta(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    try:
        result = submit_handoff_delta(
            project=str(args.get("project") or ""),
            source=str(args.get("source") or "web-chat"),
            summary=str(args.get("summary") or ""),
            decisions=args.get("decisions"),
            next_step=args.get("next_step"),
            title=args.get("title"),
            session_id=args.get("session_id"),
            inbox_dir=ctx.inbox_dir,
            home=ctx.home,
            env=ctx.env,
        )
    except ValueError as exc:
        raise McpToolError("invalid-delta", str(exc)) from exc

    if bool(args.get("merge_now", False)):
        if ctx.handoff_merger is not None:
            result["merge"] = ctx.handoff_merger(result["project"])
        else:
            report = run_auto_handoff(
                idle_minutes=0,
                apply=True,
                projects=[result["project"]],
                adapter_names=["push"],
                home=ctx.home,
                env=ctx.env,
            )
            result["merge"] = report.to_dict()
    return result


def tool_create_task(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    raw_title = str(args.get("title") or "").strip()
    if not raw_title:
        raise McpToolError("invalid-title", "title не может быть пустым")

    safe_title = redact_text(raw_title)
    safe_description = redact_text(str(args.get("description") or "").strip())
    project = str(args.get("project") or "").strip() or None
    raw_labels = args.get("labels")
    labels = [redact_text(str(item).strip()) for item in raw_labels if str(item).strip()] if isinstance(raw_labels, list) else []
    priority = int(args.get("priority", 0) or 0)

    try:
        cfg = None
        if ctx.kanban_factory is not None:
            provider = ctx.kanban_factory()
        else:
            cfg = load_kanban_config(home=ctx.home, env=ctx.env)
            provider = create_kanban_provider(cfg)
        target_project = project or (cfg.default_project if cfg is not None else None)
        if not target_project:
            raise KanbanError("config", "укажите project или ONEAM_KANBAN_PROJECT")
        task = provider.create_task(
            target_project,
            safe_title,
            description=safe_description,
            priority=priority,
            labels=labels or None,
        )
    except KanbanError as exc:
        raise McpToolError(exc.category, str(exc)) from exc
    except Exception as exc:
        raise McpToolError("kanban-error", redact_text(str(exc))) from exc

    task_dict = task.to_dict() if hasattr(task, "to_dict") else dict(task)
    return {
        "ok": True,
        "task": {
            "id": task_dict.get("id"),
            "project_id": task_dict.get("project_id"),
            "title": redact_text(str(task_dict.get("title") or "")),
            "priority": task_dict.get("priority", 0),
            "labels": task_dict.get("labels", []),
        },
    }


def _clean_str_list(value: Any, *, max_items: int = 30, max_item_chars: int = 1000) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = [line.strip().lstrip("-*• ").strip() for line in value.splitlines()]
    elif isinstance(value, (list, tuple)):
        raw_items = [str(item).strip() for item in value]
    else:
        return []
    cleaned: list[str] = []
    for item in raw_items:
        if not item:
            continue
        safe = redact_text(item)[:max_item_chars].strip()
        if safe:
            cleaned.append(safe)
        if len(cleaned) >= max_items:
            break
    return cleaned


def _format_structured_handoff(args: Mapping[str, Any]) -> tuple[str, str | None]:
    """Build sanitized message text and optional summary from plain or structured handoff fields."""
    raw_title = redact_text(str(args.get("title") or "").strip())[:180]
    raw_summary = redact_text(str(args.get("summary") or "").strip())[:180]
    raw_message = redact_text(str(args.get("message") or "").strip())

    verified_facts = _clean_str_list(args.get("verified_facts"))
    hypotheses = _clean_str_list(args.get("hypotheses_to_verify"))
    rejected = _clean_str_list(args.get("rejected_options"))
    requested_action = redact_text(str(args.get("requested_action") or "").strip())
    done_criteria = _clean_str_list(args.get("done_criteria"))

    has_structured = any((verified_facts, hypotheses, rejected, requested_action, done_criteria))
    if not has_structured:
        summary = raw_summary or raw_title or None
        return raw_message, summary

    sections: list[str] = []
    if raw_title:
        sections.append(f"# {raw_title}")
    if raw_message:
        sections.append(raw_message)
    if verified_facts:
        sections.append("## Verified Facts\n" + "\n".join(f"- {item}" for item in verified_facts))
    if hypotheses:
        sections.append("## Hypotheses to Verify\n" + "\n".join(f"- {item}" for item in hypotheses))
    if rejected:
        sections.append("## Rejected Options\n" + "\n".join(f"- {item}" for item in rejected))
    if requested_action:
        sections.append(f"## Requested Action\n{requested_action}")
    if done_criteria:
        sections.append("## Done Criteria\n" + "\n".join(f"- {item}" for item in done_criteria))

    summary = raw_summary or raw_title or (requested_action[:180] if requested_action else None)
    return "\n\n".join(sections).strip(), summary


def tool_bridge_send(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    raw_recipient = str(args.get("to") or "").strip()
    if not raw_recipient:
        raise McpToolError("invalid-recipient", "to не может быть пустым")
    recipient = resolve_agent_id(raw_recipient)

    safe_message, safe_summary = _format_structured_handoff(args)
    if not safe_message:
        raise McpToolError("invalid-message", "message (или структурированные поля handoff) не может быть пустым")

    sender = str(args.get("sender") or "web-chat").strip() or "web-chat"
    kind = str(args.get("kind") or "task").strip() or "task"
    raw_topic = str(args.get("topic") or "").strip() or None
    revision: int | None = None
    if raw_topic is not None:
        raw_rev = args.get("revision", 1)
        try:
            revision = int(raw_rev)
        except (TypeError, ValueError) as exc:
            raise McpToolError("invalid-revision", "revision должен быть целым числом >= 1") from exc

    try:
        bridge = open_bridge(db=ctx.bridge_db, home=ctx.home, env=ctx.env)
        sent = bridge.enqueue(
            sender=sender,
            recipient=recipient,
            message=safe_message,
            summary=safe_summary or "",
            kind=kind,
            topic=raw_topic,
            revision=revision,
        )
    except BridgeError as exc:
        raise McpToolError("bridge-error", str(exc)) from exc

    response: dict[str, Any] = {
        "ok": True,
        "seq": sent.get("seq"),
        "id": sent.get("id"),
        "sender": sent.get("sender"),
        "recipient": sent.get("recipient"),
        "topic": sent.get("topic"),
        "revision": sent.get("revision"),
        "kind": sent.get("kind"),
        "state": sent.get("state"),
        "summary": sent.get("summary"),
    }
    if raw_recipient != recipient:
        response["alias_resolved_from"] = raw_recipient
    roster_path = (ctx.personal_dir / "wiki/ecosystem/fleet-roster.md").resolve()
    known_agents = load_known_agents(
        ctx.home,
        roster_path=roster_path if _is_within(roster_path, ctx.personal_dir.resolve()) else None,
    )
    if recipient not in known_agents:
        response["recipient_warning"] = (
            f"получатель '{recipient}' отсутствует в каноническом ростере "
            f"({', '.join(sorted(known_agents))}); проверь fleet_roster в oneam_get_context"
        )
    return response


def tool_bridge_inbox(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    recipient = str(args.get("recipient") or "web-chat").strip() or "web-chat"
    sender = str(args.get("sender") or "").strip() or None
    mode = str(args.get("mode") or "offer").strip().lower()
    if mode not in ("offer", "status"):
        raise McpToolError("invalid-mode", "mode должен быть 'offer' или 'status'")
    message_id = str(args.get("message_id") or "").strip() or None

    raw_limit = args.get("limit", DEFAULT_BRIDGE_INBOX_LIMIT)
    try:
        limit = max(1, min(MAX_BRIDGE_INBOX_LIMIT, int(raw_limit)))
    except (TypeError, ValueError) as exc:
        raise McpToolError("invalid-limit", "limit должен быть целым числом") from exc

    try:
        bridge = open_bridge(db=ctx.bridge_db, home=ctx.home, env=ctx.env)
        if mode == "offer":
            raw_messages = bridge.offer(recipient, sender=sender, limit=limit)
        else:
            raw_messages = bridge.status(recipient, message_id=message_id)[:limit]
        stops = bridge.active_stops(recipient)
    except BridgeError as exc:
        raise McpToolError("bridge-error", str(exc)) from exc

    sanitized_messages: list[dict[str, Any]] = []
    for msg in raw_messages:
        entry: dict[str, Any] = {
            "seq": msg.get("seq"),
            "id": msg.get("id"),
            "from": msg.get("from") or msg.get("sender"),
            "to": msg.get("to") or msg.get("recipient"),
            "topic": msg.get("topic"),
            "revision": msg.get("revision"),
            "kind": msg.get("kind"),
            "state": msg.get("state"),
            "summary": redact_text(str(msg.get("summary") or "")),
            "created": msg.get("created"),
            "active_stop": bool(msg.get("active_stop")),
        }
        if "message" in msg and msg["message"] is not None:
            entry["message"] = redact_text(str(msg["message"]))
        if "evidence" in msg and msg["evidence"] is not None:
            entry["evidence"] = msg["evidence"]
        sanitized_messages.append(entry)

    sanitized_stops = [
        {
            "id": st.get("id"),
            "sender": st.get("sender"),
            "topic": st.get("topic"),
            "summary": redact_text(str(st.get("summary") or "")),
            "created": st.get("created"),
        }
        for st in stops
    ]

    return {
        "ok": True,
        "recipient": recipient,
        "mode": mode,
        "count": len(sanitized_messages),
        "messages": sanitized_messages,
        "active_stops": sanitized_stops,
    }


def tool_bridge_ack(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    message_id = str(args.get("message_id") or "").strip()
    if not message_id:
        raise McpToolError("invalid-message-id", "message_id не может быть пустым")
    recipient = str(args.get("recipient") or "web-chat").strip() or "web-chat"
    notes = redact_text(str(args.get("notes") or "").strip())[:500]

    evidence: dict[str, Any] = {"source": "oneam-mcp"}
    if notes:
        evidence["notes"] = notes

    try:
        bridge = open_bridge(db=ctx.bridge_db, home=ctx.home, env=ctx.env)
        acked = bridge.acknowledge(recipient, message_id, evidence=evidence)
    except BridgeError as exc:
        raise McpToolError("bridge-error", str(exc)) from exc

    return {
        "ok": True,
        "id": acked.get("id"),
        "recipient": acked.get("recipient"),
        "state": acked.get("state"),
        "delivered": acked.get("delivered"),
        "evidence": acked.get("evidence"),
    }


def tool_bridge_verify(ctx: McpVaultContext, args: Mapping[str, Any]) -> dict[str, Any]:
    message_id = str(args.get("message_id") or "").strip()
    if not message_id:
        raise McpToolError("invalid-message-id", "message_id не может быть пустым")

    recipient = str(args.get("recipient") or "web-chat").strip() or "web-chat"
    status = str(args.get("status") or "verified").strip().lower()
    if status not in VALID_VERIFY_STATUSES:
        raise McpToolError(
            "invalid-status",
            f"status должен быть одним из: {', '.join(VALID_VERIFY_STATUSES)}",
        )

    confirmed = _clean_str_list(args.get("confirmed_facts"))
    refuted = _clean_str_list(args.get("refuted_claims"))
    changes = _clean_str_list(args.get("changes"))
    questions = _clean_str_list(args.get("open_questions"))
    notes = redact_text(str(args.get("notes") or "").strip())[:2000]
    gdrive_url = redact_text(str(args.get("gdrive_url") or "").strip())[:500]
    ack_original = bool(args.get("ack_original", True))

    try:
        bridge = open_bridge(db=ctx.bridge_db, home=ctx.home, env=ctx.env)
        matches = bridge.status(recipient, message_id=message_id)
    except BridgeError as exc:
        raise McpToolError("bridge-error", str(exc)) from exc

    original = matches[0] if matches else None
    reply_to = str(args.get("reply_to") or "").strip()
    if not reply_to and original is not None:
        reply_to = str(original.get("sender") or "").strip()

    evidence: dict[str, Any] = {
        "source": "oneam-mcp",
        "verification_status": status,
    }
    if gdrive_url:
        evidence["gdrive_url"] = gdrive_url
    if notes:
        evidence["notes"] = notes[:300]

    acked_flag = False
    if (
        ack_original
        and original is not None
        and resolve_agent_id(str(original.get("recipient") or "")) == resolve_agent_id(recipient)
    ):
        orig_state = original.get("state")
        if orig_state == "offered":
            try:
                bridge.acknowledge(recipient, message_id, evidence=evidence)
                acked_flag = True
            except BridgeError as exc:
                raise McpToolError("bridge-error", str(exc)) from exc
        elif orig_state == "delivered-to-context":
            acked_flag = True

    report_sections: list[str] = [
        f"Verification report for `{message_id}` (status: **{status}**)"
    ]
    if confirmed:
        report_sections.append("## Confirmed Facts\n" + "\n".join(f"- {item}" for item in confirmed))
    if refuted:
        report_sections.append("## Refuted Claims\n" + "\n".join(f"- {item}" for item in refuted))
    if changes:
        report_sections.append("## Changes\n" + "\n".join(f"- {item}" for item in changes))
    if questions:
        report_sections.append("## Open Questions\n" + "\n".join(f"- {item}" for item in questions))
    if notes:
        report_sections.append(f"## Notes\n{notes}")
    if gdrive_url:
        report_sections.append(f"## Report URL\n{gdrive_url}")

    reply_payload: dict[str, Any] | None = None
    if reply_to and reply_to != recipient:
        summary = f"verify[{status}]: {message_id[:16]}"
        try:
            sent = bridge.enqueue(
                sender=recipient,
                recipient=reply_to,
                message="\n\n".join(report_sections),
                summary=summary,
                kind="status",
            )
        except BridgeError as exc:
            raise McpToolError("bridge-error", str(exc)) from exc
        reply_payload = {
            "seq": sent.get("seq"),
            "id": sent.get("id"),
            "to": sent.get("recipient"),
            "state": sent.get("state"),
        }

    return {
        "ok": True,
        "message_id": message_id,
        "verification_status": status,
        "acked": acked_flag,
        "reply_sent": reply_payload,
        "gdrive_url": gdrive_url or None,
    }


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "oneam_get_context",
        "description": "Загрузить свежий handoff проекта, карту вики personal/index.md, ростер флота (personal/wiki/ecosystem/fleet-roster.md) и открытые задачи Kanban (только personal, PII/секреты замаскированы).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Slug проекта (например, oneam)"},
                "include_tasks": {"type": "boolean", "default": True, "description": "Включить открытые задачи Kanban"},
                "include_roster": {"type": "boolean", "default": True, "description": "Включить ростер флота (personal/wiki/ecosystem/fleet-roster.md), если он есть"},
            },
            "required": ["project"],
        },
    },
    {
        "name": "oneam_read_wiki",
        "description": "Прочитать страницу базы знаний из personal/wiki/ (PII/секреты замаскированы).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Относительный путь внутри personal/wiki/ (например, oneam/architecture.md)"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "oneam_search_wiki",
        "description": "Поиск по страницам personal/wiki/ и personal/handoffs/ (PII/секреты замаскированы).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поисковый запрос"},
                "limit": {"type": "integer", "default": DEFAULT_SEARCH_LIMIT, "minimum": 1, "maximum": MAX_SEARCH_LIMIT},
            },
            "required": ["query"],
        },
    },
    {
        "name": "oneam_submit_handoff_delta",
        "description": "Сдать структурированную дельту веб-чата (summary, decisions, next_step) в локальный push-inbox для слияния в единый handoff проекта.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Slug проекта"},
                "source": {"type": "string", "default": "web-chat", "description": "Источник (gemini-web, chatgpt-web и т.п.)"},
                "summary": {"type": "string", "description": "Краткие итоги сессии"},
                "decisions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Принятые решения",
                },
                "next_step": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Следующие шаги",
                },
                "title": {"type": "string", "description": "Короткий заголовок сессии"},
                "merge_now": {"type": "boolean", "default": False, "description": "Сразу запустить слияние в handoff"},
            },
            "required": ["project", "summary"],
        },
    },
    {
        "name": "oneam_create_task",
        "description": "Создать задачу в OneAM Kanban (Vikunja). PII и секреты автоматически маскируются.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Заголовок задачи"},
                "description": {"type": "string", "description": "Описание задачи"},
                "project": {"type": "string", "description": "Имя или ID проекта Kanban"},
                "labels": {"type": "array", "items": {"type": "string"}, "description": "Метки задачи"},
                "priority": {"type": "integer", "default": 0, "description": "Приоритет (0..5)"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "oneam_bridge_send",
        "description": "Отправить задачу, статус или структурированный handoff агенту в OneAM session-bridge (например, hub-node, worker-node, rig — алиас agy маршрутизируется в rig, hermes, gemini, chatgpt-web). Полные правила маршрутизации — в fleet_roster из oneam_get_context. PII и секреты автоматически маскируются.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Канонический ID получателя (например, hub-node, worker-node, rig, hermes, gemini, chatgpt-web; алиас agy -> rig)"},
                "message": {"type": "string", "description": "Текст сообщения (опционален, если переданы структурированные поля handoff)"},
                "title": {"type": "string", "description": "Заголовок структурированного handoff"},
                "summary": {"type": "string", "description": "Краткая тема (до 180 симв.)"},
                "topic": {"type": "string", "description": "Имя треда/топика (при указании revision по умолчанию 1)"},
                "revision": {"type": "integer", "minimum": 1, "description": "Номер ревизии для topic"},
                "verified_facts": {"type": "array", "items": {"type": "string"}, "description": "Подтверждённые факты с датой и источником"},
                "hypotheses_to_verify": {"type": "array", "items": {"type": "string"}, "description": "Гипотезы для проверки на стороне получателя"},
                "rejected_options": {"type": "array", "items": {"type": "string"}, "description": "Отвергнутые варианты и причины"},
                "requested_action": {"type": "string", "description": "Конкретное запрашиваемое действие"},
                "done_criteria": {"type": "array", "items": {"type": "string"}, "description": "Критерии завершения задачи"},
                "kind": {
                    "type": "string",
                    "enum": ["task", "status", "constraint"],
                    "default": "task",
                },
                "sender": {"type": "string", "default": "web-chat", "description": "ID отправителя"},
            },
            "required": ["to"],
        },
    },
    {
        "name": "oneam_bridge_inbox",
        "description": "Прочитать входящие сообщения и активные STOP из OneAM session-bridge для указанного получателя (mode='offer' выдаёт полные тексты и переводит их в offered; mode='status' читает метаданные без смены состояния).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "recipient": {"type": "string", "default": "web-chat", "description": "ID получателя (например, web-chat, gemini, rig)"},
                "sender": {"type": "string", "description": "Фильтр по отправителю"},
                "mode": {"type": "string", "enum": ["offer", "status"], "default": "offer"},
                "message_id": {"type": "string", "description": "ID конкретного сообщения (для mode='status')"},
                "limit": {"type": "integer", "default": DEFAULT_BRIDGE_INBOX_LIMIT, "minimum": 1, "maximum": MAX_BRIDGE_INBOX_LIMIT},
            },
        },
    },
    {
        "name": "oneam_bridge_ack",
        "description": "Подтвердить доставку offered-сообщения в контекст (перевести в delivered-to-context).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "ID сообщения из oneam_bridge_inbox"},
                "recipient": {"type": "string", "default": "web-chat", "description": "ID получателя"},
                "notes": {"type": "string", "description": "Опциональная короткая заметка в evidence"},
            },
            "required": ["message_id"],
        },
    },
    {
        "name": "oneam_bridge_verify",
        "description": "Зафиксировать результат проверки/выполнения handoff (confirmed_facts, refuted_claims, changes, open_questions, gdrive_url), подтвердить исходное сообщение и отправить отчёт отправителю.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "ID проверяемого сообщения"},
                "recipient": {"type": "string", "default": "web-chat", "description": "Кто проверял (получатель исходного сообщения)"},
                "reply_to": {"type": "string", "description": "Кому отправить отчёт (по умолчанию отправителю исходного сообщения)"},
                "status": {
                    "type": "string",
                    "enum": list(VALID_VERIFY_STATUSES),
                    "default": "verified",
                },
                "confirmed_facts": {"type": "array", "items": {"type": "string"}, "description": "Подтверждённые факты (с датой и источником)"},
                "refuted_claims": {"type": "array", "items": {"type": "string"}, "description": "Опровергнутые утверждения"},
                "changes": {"type": "array", "items": {"type": "string"}, "description": "Внесённые изменения"},
                "open_questions": {"type": "array", "items": {"type": "string"}, "description": "Открытые вопросы"},
                "notes": {"type": "string", "description": "Дополнительный контекст"},
                "gdrive_url": {"type": "string", "description": "Ссылка на итоговый документ в Google Drive"},
                "ack_original": {"type": "boolean", "default": True, "description": "Автоматически подтвердить исходное offered-сообщение"},
            },
            "required": ["message_id"],
        },
    },
]

_TOOL_HANDLERS: dict[str, Callable[[McpVaultContext, Mapping[str, Any]], dict[str, Any]]] = {
    "oneam_get_context": tool_get_context,
    "oneam_read_wiki": tool_read_wiki,
    "oneam_search_wiki": tool_search_wiki,
    "oneam_submit_handoff_delta": tool_submit_handoff_delta,
    "oneam_create_task": tool_create_task,
    "oneam_bridge_send": tool_bridge_send,
    "oneam_bridge_inbox": tool_bridge_inbox,
    "oneam_bridge_ack": tool_bridge_ack,
    "oneam_bridge_verify": tool_bridge_verify,
}


def call_mcp_tool(
    name: str,
    arguments: Mapping[str, Any] | None,
    ctx: McpVaultContext,
) -> dict[str, Any]:
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise McpToolError("unknown-tool", f"неизвестный инструмент MCP: {name}")
    safe_args = arguments if isinstance(arguments, Mapping) else {}
    return handler(ctx, safe_args)


def format_tool_result_text(result: Mapping[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2)
