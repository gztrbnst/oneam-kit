"""Push-inbox SessionAdapter for web chats (Gemini, ChatGPT, external tools)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence
import uuid

from rig_client.client import atomic_write_text

from ..models import (
    DEFAULT_DIGEST_MAX_CHARS,
    DEFAULT_IDLE_MINUTES,
    ArchiveResult,
    IdleSession,
    SessionAdapter,
    redact_text,
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
MAX_DELTA_FIELD_CHARS = 12_000


def default_inbox_dir(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    env_map = env if env is not None else os.environ
    override = env_map.get("ONEAM_HANDOFF_INBOX_DIR")
    if override and override.strip():
        return Path(override).expanduser()
    base_home = (home or Path.home()).expanduser()
    return base_home / ".local/share/oneam/handoff-inbox"


def validate_project_slug(project: str) -> str:
    cleaned = (project or "").strip().lower()
    if not cleaned or not _SLUG_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"некорректный slug проекта: {project!r}")
    return cleaned


def validate_source_name(source: str) -> str:
    cleaned = (source or "").strip().lower()
    if not cleaned or not _SOURCE_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"некорректный источник дельты: {source!r}")
    return cleaned


def _normalize_list_or_text(value: str | Sequence[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        lines = [line.strip().lstrip("-*• ").strip() for line in value.splitlines()]
        items = [line for line in lines if line]
    else:
        items = [str(item).strip() for item in value if str(item).strip()]
    cleaned: list[str] = []
    for item in items:
        redacted = redact_text(item)[:MAX_DELTA_FIELD_CHARS]
        if redacted:
            cleaned.append(redacted)
    return cleaned


def submit_handoff_delta(
    *,
    project: str,
    source: str,
    summary: str,
    decisions: str | Sequence[str] | None = None,
    next_step: str | Sequence[str] | None = None,
    title: str | None = None,
    session_id: str | None = None,
    inbox_dir: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Sanitize (mask PII/secrets) and enqueue a structured web-chat handoff delta."""
    slug = validate_project_slug(project)
    src = validate_source_name(source)

    raw_summary = (summary or "").strip()
    if not raw_summary:
        raise ValueError("summary не может быть пустым")
    if len(raw_summary) > MAX_DELTA_FIELD_CHARS:
        raise ValueError(f"summary превышает лимит {MAX_DELTA_FIELD_CHARS} символов")

    safe_summary = redact_text(raw_summary)
    safe_decisions = _normalize_list_or_text(decisions)
    safe_next_step = _normalize_list_or_text(next_step)
    safe_title = redact_text((title or "").strip())[:160]

    ts = float(time.time() if now is None else now)
    delta_id = (session_id or "").strip() or f"{src}-{int(ts)}-{uuid.uuid4().hex[:8]}"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", delta_id) or ".." in delta_id:
        raise ValueError(f"некорректный session_id: {delta_id!r}")

    base_dir = inbox_dir if inbox_dir is not None else default_inbox_dir(home=home, env=env)
    target_path = base_dir / slug / f"{delta_id}.json"

    redacted_changed = safe_summary != raw_summary
    if isinstance(title, str) and title.strip() and safe_title != title.strip()[:160]:
        redacted_changed = True

    record: dict[str, Any] = {
        "schema_version": 1,
        "id": delta_id,
        "project": slug,
        "source": src,
        "title": safe_title or f"{src}: {slug}",
        "summary": safe_summary,
        "decisions": safe_decisions,
        "next_step": safe_next_step,
        "created_at": ts,
        "created_iso": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    atomic_write_text(target_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")

    return {
        "ok": True,
        "id": delta_id,
        "project": slug,
        "source": src,
        "path": str(target_path),
        "created_at": ts,
        "redacted": redacted_changed,
    }


class PushInboxAdapter(SessionAdapter):
    """Reads pushed web-chat session deltas from local inbox and archives processed files."""

    name = "push"

    def __init__(
        self,
        *,
        home: Path | None = None,
        env: Mapping[str, str] | None = None,
        inbox_dir: Path | None = None,
    ) -> None:
        self._home = (home or Path.home()).expanduser()
        self._env = env if env is not None else os.environ
        self._inbox_dir = inbox_dir if inbox_dir is not None else default_inbox_dir(home=self._home, env=self._env)

    @property
    def inbox_dir(self) -> Path:
        return self._inbox_dir

    def is_available(self) -> bool:
        return True

    def list_idle_sessions(
        self,
        idle_minutes: int = DEFAULT_IDLE_MINUTES,
        *,
        now: float | None = None,
    ) -> list[IdleSession]:
        del idle_minutes, now  # Push deltas are already explicitly finalized by the sender.
        if not self._inbox_dir.is_dir():
            return []

        sessions: list[IdleSession] = []
        for project_dir in sorted(self._inbox_dir.iterdir()):
            if not project_dir.is_dir():
                continue
            if project_dir.name in ("processed", "archive") or project_dir.name.startswith("."):
                continue
            try:
                dir_slug = validate_project_slug(project_dir.name)
            except ValueError:
                continue

            for file_path in sorted(project_dir.glob("*.json")):
                if not file_path.is_file() or file_path.name.startswith("."):
                    continue
                try:
                    data = json.loads(file_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                delta_id = str(data.get("id") or file_path.stem).strip()
                if not delta_id:
                    continue
                try:
                    slug = validate_project_slug(str(data.get("project") or dir_slug))
                except ValueError:
                    slug = dir_slug
                source = str(data.get("source") or "web-chat").strip()
                raw_ts = data.get("created_at")
                try:
                    updated_at = float(raw_ts) if raw_ts is not None else file_path.stat().st_mtime
                except (TypeError, ValueError, OSError):
                    updated_at = time.time()
                title = str(data.get("title") or f"{source}: {slug}").strip()
                sessions.append(
                    IdleSession(
                        adapter=self.name,
                        session_id=delta_id,
                        cwd=None,
                        updated_at=updated_at,
                        title=title,
                        source_path=str(file_path),
                        extra={
                            "project_slug": slug,
                            "source": source,
                        },
                    )
                )

        sessions.sort(key=lambda item: item.updated_at)
        return sessions

    def extract_digest(
        self,
        session: IdleSession,
        *,
        max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
    ) -> str:
        if not session.source_path:
            return ""
        path = Path(session.source_path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if not isinstance(data, dict):
            return ""

        parts: list[str] = []
        source = str(data.get("source") or "web-chat").strip()
        parts.append(f"Источник (push): {source}")

        summary = str(data.get("summary") or "").strip()
        if summary:
            parts.append(f"Итоги сессии:\n{summary}")

        decisions = data.get("decisions")
        if isinstance(decisions, list) and decisions:
            bullet_lines = "\n".join(f"- {str(item).strip()}" for item in decisions if str(item).strip())
            if bullet_lines:
                parts.append(f"Принятые решения:\n{bullet_lines}")
        elif isinstance(decisions, str) and decisions.strip():
            parts.append(f"Принятые решения:\n{decisions.strip()}")

        next_step = data.get("next_step")
        if isinstance(next_step, list) and next_step:
            bullet_lines = "\n".join(f"- {str(item).strip()}" for item in next_step if str(item).strip())
            if bullet_lines:
                parts.append(f"Следующий шаг:\n{bullet_lines}")
        elif isinstance(next_step, str) and next_step.strip():
            parts.append(f"Следующий шаг:\n{next_step.strip()}")

        text = redact_text("\n\n".join(parts)).strip()
        if max_chars > 0 and len(text) > max_chars:
            text = text[: max_chars - 1].rstrip() + "…"
        return text

    def archive_session(self, session: IdleSession) -> ArchiveResult:
        if not session.source_path:
            return ArchiveResult(archived=False, reason="source_path не задан")
        src = Path(session.source_path)
        if not src.is_file():
            return ArchiveResult(archived=True, reason="already-processed")

        slug = str(session.extra.get("project_slug") or src.parent.name).strip() or "unknown"
        dest_dir = self._inbox_dir / "processed" / slug
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / src.name
        if dest.exists():
            dest = dest_dir / f"{src.stem}-{int(time.time())}{src.suffix}"
        try:
            src.replace(dest)
        except OSError as exc:
            return ArchiveResult(archived=False, reason=f"ошибка перемещения: {exc}")
        return ArchiveResult(archived=True)
