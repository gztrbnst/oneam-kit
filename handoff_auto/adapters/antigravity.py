"""Antigravity (AGY) session adapter for oneam handoff auto."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from adapters.handoff import load_config

from ..models import (
    ArchiveResult,
    DEFAULT_DIGEST_MAX_CHARS,
    DEFAULT_IDLE_MINUTES,
    IdleSession,
    SessionAdapter,
    SessionStatus,
    build_bounded_digest,
)

_CHAT_ID_RE = re.compile(r"[a-zA-Z0-9_-]+")
_WIN_DRIVE_URI_RE = re.compile(r"^/[A-Za-z]:/")
_ALLOWED_TYPES = {"USER_INPUT", "PLANNER_RESPONSE"}
_ALLOWED_ROLES = {"user", "assistant", "model"}
_EXCLUDED_TYPES = {"GENERIC", "SYSTEM_MESSAGE", "TOOL_RESULT", "TOOL_CALL", "THINKING"}


def parse_timestamp(value: Any) -> float | None:
    """Parse RFC3339 / ISO-8601 string or numeric epoch seconds/milliseconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            datetime.fromtimestamp(ts, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
        return ts
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def parse_workspace_uris(raw: str | None) -> list[str]:
    """Extract local filesystem paths from Antigravity workspace_uris field."""
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except ValueError:
        values = raw.split()
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    paths: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            continue
        parsed = urlsplit(item.strip())
        if parsed.scheme == "file" and parsed.netloc in ("", "localhost") and parsed.path:
            decoded = unquote(parsed.path)
            if _WIN_DRIVE_URI_RE.match(decoded):
                decoded = decoded[1:]
            paths.append(decoded)
        elif not parsed.scheme:
            paths.append(item.strip())
    return paths


def _extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_extract_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("text", "content", "parts", "response", "user_input", "message"):
            if key in value and value[key]:
                return _extract_text(value[key])
    return ""


def _post_json(url: str, body: dict[str, Any], *, headers: dict[str, str], timeout: int = 15) -> dict[str, Any]:
    req = Request(
        url,
        data=json.dumps(body, ensure_ascii=True).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except HTTPError as exc:
        exc.close()
        raise
    result = json.loads(raw) if raw else {}
    if not isinstance(result, dict):
        raise ValueError("Antigravity RPC returned non-object JSON")
    return result


class AntigravityAdapter(SessionAdapter):
    """Adapter for Antigravity IDE/CLI conversations (RPC + local fallback)."""

    name = "antigravity"

    def __init__(
        self,
        *,
        home: Path | None = None,
        brain_dir: Path | None = None,
        summaries_db: Path | None = None,
        env: Mapping[str, str] | None = None,
        rpc_caller: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._home = (home or Path.home()).expanduser()
        self.local_only = load_config(self._home).get("antigravity_local_only") is True
        self._brain_dir = (
            brain_dir
            or Path(self._env.get("AGY_BRAIN_DIR") or (self._home / ".gemini/antigravity/brain"))
        ).expanduser()
        self._summaries_db = (
            summaries_db
            or Path(
                self._env.get("AGY_SUMMARIES_DB")
                or (self._home / ".gemini/antigravity/conversation_summaries.db")
            )
        ).expanduser()
        self._rpc_caller = rpc_caller
        self._rpc_all_cache: dict[str, dict[str, Any]] | None = None

    def has_rpc(self) -> bool:
        if self.local_only:
            return False
        if self._rpc_caller is not None:
            return True
        return bool(self._env.get("ANTIGRAVITY_LS_ADDRESS") and self._env.get("ANTIGRAVITY_CSRF_TOKEN"))

    def is_available(self) -> bool:
        return self.has_rpc() or self._brain_dir.is_dir()

    def _call_rpc(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        if self._rpc_caller is not None:
            return self._rpc_caller(method, body)
        addr = self._env.get("ANTIGRAVITY_LS_ADDRESS")
        csrf = self._env.get("ANTIGRAVITY_CSRF_TOKEN")
        if not addr or not csrf:
            raise RuntimeError("ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are not set")
        headers = {
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        }
        return _post_json(f"http://{addr}/product.v1.ConversationService/{method}", body, headers=headers)

    def _list_rpc_conversations(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        conversations: list[dict[str, Any]] = []
        seen_tokens: set[str] = set()
        body: dict[str, Any] = {"pageSize": 100, "includeArchived": bool(include_archived)}
        while True:
            page = self._call_rpc("ListConversations", body)
            rows = page.get("conversations", [])
            if not isinstance(rows, list):
                raise ValueError("invalid ListConversations response")
            conversations.extend(row for row in rows if isinstance(row, dict))
            token = page.get("nextPageToken")
            if not token:
                return conversations
            if not isinstance(token, str) or token in seen_tokens:
                raise ValueError("invalid ListConversations pageToken")
            seen_tokens.add(token)
            body["pageToken"] = token

    def _load_summaries_and_archived(self) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
        if not self._summaries_db.is_file():
            return {}, set()
        db_uri = f"{self._summaries_db.resolve().as_uri()}?mode=ro"
        summaries: dict[str, list[dict[str, Any]]] = {}
        archived_ids: set[str] = set()
        try:
            with closing(sqlite3.connect(db_uri, uri=True, timeout=1.0)) as conn:
                conn.row_factory = sqlite3.Row
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversation_summaries)")}
                if "conversation_id" in columns:
                    fields = ["conversation_id"]
                    for col in (
                        "workspace_uris",
                        "parent_conversation_id",
                        "not_fully_idle",
                        "last_modified_time",
                        "title",
                        "status",
                        "killed",
                        "archived",
                    ):
                        fields.append(col if col in columns else f"NULL AS {col}")
                    for row in conn.execute(f"SELECT {', '.join(fields)} FROM conversation_summaries"):
                        conv_id = str(row["conversation_id"])
                        row_dict = dict(row)
                        summaries.setdefault(conv_id, []).append(row_dict)
                        if row_dict.get("archived"):
                            archived_ids.add(conv_id)

                fts_columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations_fts)")}
                if {"conversation_id", "archived"}.issubset(fts_columns):
                    for row in conn.execute(
                        "SELECT DISTINCT conversation_id FROM conversations_fts WHERE archived = 1"
                    ):
                        if row["conversation_id"]:
                            archived_ids.add(str(row["conversation_id"]))
        except (OSError, sqlite3.Error):
            return {}, set()
        return summaries, archived_ids

    def _load_summaries(self) -> dict[str, list[dict[str, Any]]]:
        summaries, _ = self._load_summaries_and_archived()
        return summaries

    def _transcript_last_activity(self, path: Path) -> float | None:
        latest: float | None = None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(entry, dict):
                        continue
                    ts = parse_timestamp(entry.get("created_at"))
                    if ts is not None and (latest is None or ts > latest):
                        latest = ts
        except OSError:
            return None
        if latest is None:
            try:
                latest = path.stat().st_mtime
            except OSError:
                return None
        return latest

    def list_idle_sessions(
        self,
        idle_minutes: int = DEFAULT_IDLE_MINUTES,
        *,
        now: float | None = None,
    ) -> list[IdleSession]:
        current_id = self._env.get("ANTIGRAVITY_CONVERSATION_ID")
        now_ts = time.time() if now is None else float(now)
        min_idle_sec = max(0, int(idle_minutes)) * 60
        summaries, archived_ids = self._load_summaries_and_archived()

        rpc_mode = self.has_rpc()
        candidates: list[dict[str, Any]] = []
        if rpc_mode:
            try:
                candidates = self._list_rpc_conversations()
            except Exception:
                rpc_mode = False

        if not rpc_mode:
            if not self._brain_dir.is_dir():
                return []
            for transcript in sorted(self._brain_dir.glob("*/.system_generated/logs/transcript.jsonl")):
                candidates.append({"id": transcript.parents[2].name})

        sessions: list[IdleSession] = []
        seen: set[str] = set()
        for chat in candidates:
            conv_id = chat.get("id")
            if not isinstance(conv_id, str) or not _CHAT_ID_RE.fullmatch(conv_id):
                continue
            if conv_id in seen or conv_id == current_id:
                continue
            seen.add(conv_id)

            rows = summaries.get(conv_id, [])
            if rpc_mode:
                state = chat.get("state") or {}
                annotations = chat.get("annotations") or {}
                metadata = chat.get("metadata") or {}
                if state.get("runState") and state.get("runState") != "RUN_STATE_IDLE":
                    continue
                if annotations.get("pinned") is True or annotations.get("archived") is True:
                    continue
                if metadata.get("parentConversationId"):
                    continue
            else:
                if conv_id in archived_ids:
                    continue
                if any(row.get("parent_conversation_id") for row in rows):
                    continue
                if any(row.get("not_fully_idle") for row in rows):
                    continue
                if any(row.get("killed") for row in rows):
                    continue
                if any(row.get("status") and row.get("status") != "CASCADE_RUN_STATUS_IDLE" for row in rows):
                    continue

            transcript = self._brain_dir / conv_id / ".system_generated/logs/transcript.jsonl"
            if not transcript.is_file():
                continue

            timestamps: list[float] = []
            ts_transcript = self._transcript_last_activity(transcript)
            if ts_transcript is not None:
                timestamps.append(ts_transcript)
            if rpc_mode:
                ts_rpc = parse_timestamp((chat.get("state") or {}).get("updateTime"))
                if ts_rpc is not None:
                    timestamps.append(ts_rpc)
            else:
                for row in rows:
                    ts_row = parse_timestamp(row.get("last_modified_time"))
                    if ts_row is not None:
                        timestamps.append(ts_row)

            if not timestamps:
                continue
            updated_at = max(timestamps)
            if now_ts - updated_at < min_idle_sec:
                continue

            workspace_paths: list[str] = []
            for row in rows:
                for p in parse_workspace_uris(row.get("workspace_uris")):
                    if p not in workspace_paths:
                        workspace_paths.append(p)
            cwd = workspace_paths[0] if workspace_paths else None

            title = ""
            if rpc_mode:
                annotations = chat.get("annotations") or {}
                state = chat.get("state") or {}
                title = str(annotations.get("title") or state.get("summary") or "").strip()
            elif rows:
                title = str(rows[0].get("title") or "").strip()

            sessions.append(
                IdleSession(
                    adapter=self.name,
                    session_id=conv_id,
                    cwd=cwd,
                    updated_at=updated_at,
                    title=title,
                    source_path=str(transcript),
                    extra={"workspace_paths": workspace_paths, "rpc_mode": rpc_mode},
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

        messages: list[tuple[str, str]] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(entry, dict):
                        continue
                    entry_type = str(entry.get("type") or "").upper()
                    role = str(entry.get("role") or "").lower()

                    if entry_type in _EXCLUDED_TYPES or role in ("tool", "system", "developer"):
                        continue

                    if entry_type == "USER_INPUT":
                        label = "user"
                        raw = entry.get("content") or entry.get("user_input") or entry.get("text")
                    elif entry_type == "PLANNER_RESPONSE":
                        label = "assistant"
                        raw = entry.get("content") or entry.get("response") or entry.get("text")
                    elif role in _ALLOWED_ROLES and not entry_type:
                        label = "assistant" if role == "model" else role
                        raw = entry.get("content") or entry.get("message") or entry.get("text")
                    else:
                        continue

                    text = _extract_text(raw).strip()
                    if text:
                        messages.append((label, text))
        except OSError:
            return ""

        return build_bounded_digest(messages, max_chars=max_chars)

    def archive_session(self, session: IdleSession) -> ArchiveResult:
        if self.local_only:
            return ArchiveResult(archived=False, reason="local_only")
        if not self.has_rpc():
            return ArchiveResult(archived=False, reason="rpc_unavailable", deferred=True)
        self._call_rpc(
            "UpdateConversation",
            {
                "conversationId": session.session_id,
                "annotations": {"archived": True},
            },
        )
        return ArchiveResult(archived=True)

    def get_session_status(self, session_id: str) -> SessionStatus:
        if not isinstance(session_id, str) or not _CHAT_ID_RE.fullmatch(session_id):
            return SessionStatus(found=False, reason="invalid_session_id")

        rpc_chat: dict[str, Any] | None = None
        rpc_used = False
        if self.has_rpc():
            if self._rpc_all_cache is None:
                try:
                    rows_rpc = self._list_rpc_conversations(include_archived=True)
                    self._rpc_all_cache = {
                        str(item["id"]): item for item in rows_rpc if isinstance(item.get("id"), str)
                    }
                except Exception:
                    self._rpc_all_cache = None
            if self._rpc_all_cache is not None:
                rpc_used = True
                rpc_chat = self._rpc_all_cache.get(session_id)

        summaries, archived_ids = self._load_summaries_and_archived()
        rows = summaries.get(session_id, [])
        transcript = self._brain_dir / session_id / ".system_generated/logs/transcript.jsonl"
        has_transcript = transcript.is_file()

        if rpc_chat is None and not rows and not has_transcript:
            return SessionStatus(found=False, reason="not_found")
        if rpc_used and rpc_chat is None:
            return SessionStatus(found=False, reason="not_found_in_rpc")

        timestamps: list[float] = []
        if has_transcript:
            ts_tr = self._transcript_last_activity(transcript)
            if ts_tr is not None:
                timestamps.append(ts_tr)
        for row in rows:
            ts_row = parse_timestamp(row.get("last_modified_time"))
            if ts_row is not None:
                timestamps.append(ts_row)

        is_archived = session_id in archived_ids
        is_pinned = False
        is_running = any(row.get("not_fully_idle") for row in rows) or any(
            row.get("status") and row.get("status") != "CASCADE_RUN_STATUS_IDLE" for row in rows
        )

        if rpc_chat is not None:
            state = rpc_chat.get("state") or {}
            annotations = rpc_chat.get("annotations") or {}
            ts_rpc = parse_timestamp(state.get("updateTime"))
            if ts_rpc is not None:
                timestamps.append(ts_rpc)
            if annotations.get("archived") is True:
                is_archived = True
            if annotations.get("pinned") is True:
                is_pinned = True
            run_state = state.get("runState")
            if run_state and run_state != "RUN_STATE_IDLE":
                is_running = True

        updated_at = max(timestamps) if timestamps else None
        return SessionStatus(
            found=True,
            updated_at=updated_at,
            archived=is_archived,
            pinned=is_pinned,
            running=is_running,
        )
