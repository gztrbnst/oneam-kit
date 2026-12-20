"""Canonical data models, SessionAdapter contract, and PII/secret redaction."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
from typing import Any

from kanban.pii import redact_pii

DEFAULT_IDLE_MINUTES = 30
DEFAULT_DIGEST_MAX_CHARS = 10_000
DEFAULT_MESSAGE_MAX_CHARS = 1_500

_CLI_SECRET_RE = re.compile(
    r"""(?P<key>--(?:api[-_]?key|token|password|passwd|secret)[ \t]+)"""
    r"""(?!\[REDACTED\])"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;\]}]+)""",
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"```[^\n]*\n.*?\n```", re.DOTALL)


@dataclass(frozen=True)
class IdleSession:
    """Unified metadata for a cold, unarchived session from any AI harness."""

    adapter: str
    session_id: str
    cwd: str | None
    updated_at: float
    title: str = ""
    source_path: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def state_key(self) -> str:
        return f"{self.adapter}:{self.session_id}"

    def to_dict(self) -> dict[str, Any]:
        compact_title = " ".join(redact_text(self.title).split())
        if len(compact_title) > 120:
            compact_title = compact_title[:119] + "…"
        return {
            "adapter": self.adapter,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "updated_at": self.updated_at,
            "title": compact_title,
        }


@dataclass(frozen=True)
class ArchiveResult:
    """Outcome of attempting to archive a session in its native client."""

    archived: bool
    reason: str | None = None
    deferred: bool = False


@dataclass(frozen=True)
class SessionStatus:
    """Live status snapshot of a session used by `oneam handoff prune`."""

    found: bool
    updated_at: float | None = None
    archived: bool = False
    pinned: bool = False
    running: bool = False
    reason: str | None = None


class SessionAdapter(ABC):
    """Pluggable contract for an AI client/contour participating in auto-handoff."""

    name: str = ""

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if this adapter can inspect sessions on the current host."""

    @abstractmethod
    def list_idle_sessions(
        self,
        idle_minutes: int = DEFAULT_IDLE_MINUTES,
        *,
        now: float | None = None,
    ) -> list[IdleSession]:
        """Return unarchived, non-running sessions idle for at least idle_minutes."""

    @abstractmethod
    def extract_digest(
        self,
        session: IdleSession,
        *,
        max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
    ) -> str:
        """Return a compact, tool-output-free digest of user/assistant exchanges."""

    @abstractmethod
    def archive_session(self, session: IdleSession) -> ArchiveResult:
        """Archive the session in its native client."""

    def get_session_status(self, session_id: str) -> SessionStatus | None:
        """Return live status for a previously handed-off session, or None if unsupported."""
        del session_id
        return None


def redact_text(text: str, *, placeholder: str = "[REDACTED]") -> str:
    """Redact PII and secrets using kanban/pii.py rules plus CLI secret flags."""
    if not text:
        return ""
    cleaned = redact_pii(text, placeholder=placeholder)
    cleaned = _CLI_SECRET_RE.sub(rf"\g<key>{placeholder}", cleaned)
    return cleaned


def strip_large_code_dumps(text: str, *, max_fence_chars: int = 400) -> str:
    """Replace oversized fenced code blocks with a compact marker."""
    if not text or "```" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        block = match.group(0)
        if len(block) <= max_fence_chars:
            return block
        return "[блок кода опущен]"

    return _CODE_FENCE_RE.sub(_replace, text)


@dataclass
class DigestStats:
    dropped_messages: int = 0
    shortened_messages: int = 0
    skipped_sessions: int = 0


# Keep the adapter API compatible with external session providers.
digest_stats: ContextVar[DigestStats | None] = ContextVar("digest_stats", default=None)


def build_bounded_digest(
    messages: list[tuple[str, str]],
    *,
    max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
    max_message_chars: int = DEFAULT_MESSAGE_MAX_CHARS,
) -> str:
    """Keep the most recent sanitized (role, text) pairs within max_chars."""
    if max_chars <= 0 or not messages:
        return ""
    stats = digest_stats.get()

    def shorten(value: str, size: int) -> str:
        if len(value) <= size:
            return value
        if size <= 1:
            return "…"[:size]
        left = size // 2
        return value[:left] + "…" + value[len(value) - (size - left - 1):]

    # Reserve the last two user turns, including intermediate assistant messages.
    recent = []
    users = 0
    older = iter(reversed(messages))
    for role, raw in older:
        content = redact_text(strip_large_code_dumps(raw)).strip()
        if not content:
            continue
        label = redact_text(str(role or "message")).strip()[:32]
        recent.append(f"{label}: {content}\n")
        users += label.casefold() == "user"
        if users == 2:
            break

    remaining = max_chars - sum(map(len, recent))
    if remaining < 0:
        # Share space fairly, returning unused capacity from short questions.
        available = max_chars
        order = sorted(range(len(recent)), key=lambda i: len(recent[i]))
        for count, idx in enumerate(order):
            size = available // (len(order) - count)
            if stats is not None and size < len(recent[idx]):
                if size <= 1:
                    stats.dropped_messages += 1
                else:
                    stats.shortened_messages += 1
            recent[idx] = shorten(recent[idx], size)
            available -= len(recent[idx])
    else:
        for role, raw in older:
            content = redact_text(strip_large_code_dumps(raw)).strip()
            if not content:
                continue
            label = redact_text(str(role or "message")).strip()[:32]
            entry = f"{label}: {shorten(content, max_message_chars)}\n"
            if len(entry) > remaining:
                if stats is not None:
                    stats.dropped_messages += 1
                break
            if stats is not None and len(content) > max_message_chars:
                stats.shortened_messages += 1
            recent.append(entry)
            remaining -= len(entry)
    if stats is not None:
        stats.dropped_messages += sum(1 for _, raw in older if raw.strip())
    return "".join(reversed(recent))


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text so its UTF-8 encoding fits within max_bytes without broken chars."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def strip_win_extended_prefix(raw_path: str) -> str:
    """Strip Windows extended-length prefix (\\\\?\\ or \\\\?\\UNC\\) for path matching."""
    if raw_path.startswith("\\\\?\\") or raw_path.startswith("//?/"):
        rest = raw_path[4:]
        if rest[:4].upper() in ("UNC\\", "UNC/"):
            return ("\\\\" if raw_path.startswith("\\\\") else "//") + rest[4:]
        return rest
    return raw_path
