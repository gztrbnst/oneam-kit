"""OpenAI Codex session adapter for oneam handoff auto."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping

from ..models import (
    ArchiveResult,
    DEFAULT_DIGEST_MAX_CHARS,
    DEFAULT_IDLE_MINUTES,
    IdleSession,
    SessionAdapter,
    build_bounded_digest,
    strip_win_extended_prefix,
)


def _normalize_epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return ts
    return None


def _extract_codex_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = str(item.get("type") or "")
                if item_type in ("", "input_text", "output_text", "text"):
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        parts.append(text)
        return "\n".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
    return ""


class CodexAdapter(SessionAdapter):
    """Adapter for Codex CLI/App threads backed by ~/.codex/state_5.sqlite."""

    name = "codex"

    def __init__(
        self,
        *,
        home: Path | None = None,
        codex_dir: Path | None = None,
        db_path: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._home = (home or Path.home()).expanduser()
        self._codex_dir = (
            codex_dir
            or Path(self._env.get("CODEX_HOME") or (self._home / ".codex"))
        ).expanduser()
        self._db_path = (db_path or (self._codex_dir / "state_5.sqlite")).expanduser()

    def is_available(self) -> bool:
        return self._db_path.is_file()

    def list_idle_sessions(
        self,
        idle_minutes: int = DEFAULT_IDLE_MINUTES,
        *,
        now: float | None = None,
        state: Mapping[str, float] | None = None,
    ) -> list[IdleSession]:
        if not self._db_path.is_file():
            return []

        current_id = self._env.get("CODEX_THREAD_ID")
        now_ts = time.time() if now is None else float(now)
        min_idle_sec = max(0, int(idle_minutes)) * 60

        db_uri = f"{self._db_path.resolve().as_uri()}?mode=ro"
        sessions: list[IdleSession] = []
        with closing(sqlite3.connect(db_uri, uri=True, timeout=2.0)) as conn:
            conn.row_factory = sqlite3.Row
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(threads)")}
            required = {"id", "rollout_path", "cwd", "updated_at", "archived"}
            if not required.issubset(columns):
                return []

            optional_cols = []
            for col in ("title", "is_pinned", "attached_thread_parent_id"):
                optional_cols.append(col if col in columns else f"NULL AS {col}")

            # Never import arbitrary archived chats. Only resume a known handoff.
            resume = bool(state) and "archived_at" in columns
            if resume:
                optional_cols.append("archived_at")
            query = (
                f"SELECT id, rollout_path, cwd, updated_at, archived, {', '.join(optional_cols)} "
                "FROM threads WHERE archived = 0"
                + (" OR (archived = 1 AND archived_at IS NOT NULL)" if resume else "")
            )
            for row in conn.execute(query):
                thread_id = str(row["id"] or "").strip()
                if not thread_id or thread_id == current_id:
                    continue
                if row["is_pinned"]:
                    continue
                if row["attached_thread_parent_id"]:
                    continue
                updated_at = _normalize_epoch(row["updated_at"])
                if updated_at is None:
                    continue
                if now_ts - updated_at < min_idle_sec:
                    continue

                extra = {}
                done = (state or {}).get(f"{self.name}:{thread_id}")
                if row["archived"]:
                    archived = _normalize_epoch(row["archived_at"])
                    if done is None or archived is None or updated_at <= max(done, archived):
                        continue
                    extra = {"since": done, "archived_at": archived}
                elif done is not None and updated_at > done:
                    extra = {"since": done}

                rollout_path = str(row["rollout_path"] or "").strip() or None
                raw_cwd = str(row["cwd"] or "").strip()
                cwd = strip_win_extended_prefix(raw_cwd) if raw_cwd else None
                title = str(row["title"] or "").strip()
                sessions.append(
                    IdleSession(
                        adapter=self.name,
                        session_id=thread_id,
                        cwd=cwd,
                        updated_at=updated_at,
                        title="" if extra else title,
                        extra=extra,
                        source_path=rollout_path,
                    )
                )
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
        if not path.is_file():
            return ""

        since = session.extra.get("since")
        # SQLite usually stores seconds. Millisecond databases retain precision.
        lower = int(since) + 1 if since is not None and float(since).is_integer() else since
        upper = session.updated_at
        dated = False
        commentary: set[int] = set()
        primary_messages: list[tuple[str, str]] = []
        fallback_messages: list[tuple[str, str]] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(entry, dict):
                        continue
                    if since is not None:
                        raw = entry.get("timestamp")
                        try:
                            if isinstance(raw, str):
                                stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                                if stamp.tzinfo is None:
                                    continue
                                ts = stamp.timestamp()
                            else:
                                ts = _normalize_epoch(raw)
                        except (ValueError, OverflowError, OSError):
                            continue
                        # SQLite records whole seconds, rollouts include fractions.
                        # Exclude the entire already handed-off second.
                        if ts is not None:
                            dated = True
                        if ts is None or ts <= since or ts < lower:
                            continue
                        if ts > upper and (not float(upper).is_integer() or ts >= upper + 1):
                            continue
                    entry_type = entry.get("type")
                    payload = entry.get("payload")
                    if not isinstance(payload, dict):
                        continue

                    if entry_type == "response_item":
                        if payload.get("type") != "message":
                            continue
                        role = str(payload.get("role") or "").lower()
                        if role not in ("user", "assistant"):
                            continue
                        text = _extract_codex_content(payload.get("content")).strip()
                        if text:
                            if role == "assistant" and payload.get("phase") == "commentary":
                                commentary.add(len(primary_messages))
                            primary_messages.append((role, text))
                    elif entry_type == "event_msg":
                        ev_type = payload.get("type")
                        if ev_type == "user_message":
                            text = str(payload.get("message") or payload.get("text") or "").strip()
                            if text:
                                fallback_messages.append(("user", text))
                        elif ev_type == "agent_message":
                            text = str(payload.get("message") or payload.get("text") or "").strip()
                            if text:
                                fallback_messages.append(("assistant", text))
        except OSError:
            return ""

        # Legacy open threads can have entirely undated rollouts.
        # Never replay an undated archive.
        if since is not None and not dated and "archived_at" not in session.extra:
            from dataclasses import replace
            return self.extract_digest(replace(session, extra={}), max_chars=max_chars)
        chosen = primary_messages if primary_messages else fallback_messages
        # Long continuations can lose early outcomes to progress chatter.
        if since is not None and commentary and sum(len(t) + 12 for _, t in chosen) > max_chars:
            outcomes = [msg for i, msg in enumerate(chosen) if i not in commentary]
            if any(role == "assistant" for role, _ in outcomes):
                chosen = outcomes
        return build_bounded_digest(chosen, max_chars=max_chars)

    def archive_session(self, session: IdleSession) -> ArchiveResult:
        if not self._db_path.is_file():
            return ArchiveResult(archived=False, reason="db_not_found")
        if "archived_at" in session.extra:
            return ArchiveResult(archived=True, reason="already_archived")
        now_sec = int(time.time())
        with closing(sqlite3.connect(str(self._db_path), timeout=5.0)) as conn:
            cursor = conn.execute(
                "UPDATE threads SET archived = 1, archived_at = ? WHERE id = ? AND archived = 0",
                (now_sec, session.session_id),
            )
            conn.commit()
            if cursor.rowcount > 0:
                return ArchiveResult(archived=True)
            row = conn.execute(
                "SELECT archived FROM threads WHERE id = ?",
                (session.session_id,),
            ).fetchone()
            if row is not None and row[0]:
                return ArchiveResult(archived=True, reason="already_archived")
            return ArchiveResult(archived=False, reason="not_found")
