"""Abstract kanban provider interface, domain models, and report formatters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import re
from typing import Any


_EXT_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("jira", re.compile(r"\b(?:jira[:/\s#\-]*)?([A-Z][A-Z0-9]{1,9}-\d{1,7})\b")),
    ("ticket", re.compile(r"(?i)(?:(?<!\w)(?:ticket|тикет)[\s:#№\-]+(\d{3,10}))\b")),
    ("issue", re.compile(r"(?i)(?:(?<!\w)(?:issue|gh)[\s:#№\-]+(\d{1,7}))\b")),
)


def extract_external_refs(*texts: str | None) -> dict[str, list[str]]:
    """Extract depersonalized external references (jira, ticket, issue) from task text."""
    found: dict[str, list[str]] = {}
    joined = "\n".join(t for t in texts if t)
    if not joined:
        return found
    for kind, pattern in _EXT_REF_PATTERNS:
        items: list[str] = []
        seen: set[str] = set()
        for match in pattern.finditer(joined):
            val = match.group(1).strip()
            key = val.upper()
            if val and key not in seen:
                seen.add(key)
                items.append(val)
        if items:
            found[kind] = items
    return found


@dataclass(frozen=True)
class KanbanProject:
    id: int
    title: str
    identifier: str = ""
    description: str = ""
    is_archived: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "identifier": self.identifier,
            "description": self.description,
            "is_archived": self.is_archived,
        }


@dataclass(frozen=True)
class KanbanLabel:
    id: int
    title: str
    hex_color: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "hex_color": self.hex_color,
        }


@dataclass(frozen=True)
class KanbanComment:
    id: int
    task_id: int
    text: str
    author: str = ""
    created: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "text": self.text,
            "author": self.author,
            "created": self.created,
        }


@dataclass(frozen=True)
class KanbanTask:
    id: int
    project_id: int
    title: str
    description: str = ""
    done: bool = False
    priority: int = 0
    bucket_id: int = 0
    due_date: str = ""
    labels: tuple[str, ...] = ()
    external_refs: dict[str, list[str]] = field(default_factory=dict)
    created: str = ""
    updated: str = ""
    done_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "title": self.title,
            "description": self.description,
            "done": self.done,
            "priority": self.priority,
            "bucket_id": self.bucket_id,
            "due_date": self.due_date,
            "labels": list(self.labels),
            "external_refs": dict(self.external_refs),
            "created": self.created,
            "updated": self.updated,
            "done_at": self.done_at,
        }


def format_report_markdown(report: dict[str, Any]) -> str:
    """Format a structured project report slice as Markdown."""
    project = report.get("project") or {}
    title = project.get("title") or str(project.get("id") or "unknown")
    counts = report.get("counts") or {}
    since = report.get("since")

    lines = [f"# Kanban report: {title}"]
    meta = [
        f"Всего: {counts.get('total', 0)}",
        f"Открыто: {counts.get('open', 0)}",
        f"Закрыто: {counts.get('done', 0)}",
        f"Ждёт человека: {counts.get('needs_human', 0)}",
    ]
    if since:
        meta.append(f"Период с: {since}")
    lines.append(" · ".join(meta))
    lines.append("")

    sections = (
        ("Ждёт человека", report.get("needs_human") or []),
        ("В работе / открытые", report.get("open") or []),
        ("Выполненные", report.get("done") or []),
    )
    for heading, items in sections:
        if not items:
            continue
        lines.append(f"## {heading}")
        for task in items:
            refs = task.get("external_refs") or {}
            ref_parts: list[str] = []
            for kind in ("jira", "ticket", "issue"):
                vals = refs.get(kind) or []
                if vals:
                    ref_parts.append(f"{kind}:{','.join(vals)}")
            ref_suffix = f" ({'; '.join(ref_parts)})" if ref_parts else ""
            label_list = task.get("labels") or []
            label_suffix = f" [{', '.join(label_list)}]" if label_list else ""
            mark = "x" if task.get("done") else " "
            lines.append(f"- [{mark}] #{task['id']} {task['title']}{ref_suffix}{label_suffix}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


class KanbanProvider(ABC):
    """Abstract interface implemented by concrete backends (Vikunja, etc.)."""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """Check backend connectivity and return diagnostic dict."""

    @abstractmethod
    def list_projects(self) -> list[KanbanProject]:
        """Return accessible projects."""

    @abstractmethod
    def resolve_project(self, project_ref: str | int) -> KanbanProject:
        """Resolve project by numeric ID, identifier, or title (case-insensitive)."""

    @abstractmethod
    def list_tasks(
        self,
        project_ref: str | int | None = None,
        *,
        label: str | None = None,
        done: bool | None = None,
        search: str | None = None,
        limit: int = 50,
    ) -> list[KanbanTask]:
        """List tasks with optional filtering."""

    @abstractmethod
    def get_task(self, task_id: int) -> KanbanTask:
        """Fetch a single task by ID."""

    @abstractmethod
    def create_task(
        self,
        project_ref: str | int,
        title: str,
        *,
        description: str = "",
        priority: int = 0,
        labels: list[str] | None = None,
        due_date: str | None = None,
        bucket: str | int | None = None,
    ) -> KanbanTask:
        """Create a new task after PII validation."""

    @abstractmethod
    def update_task(
        self,
        task_id: int,
        *,
        title: str | None = None,
        description: str | None = None,
        done: bool | None = None,
        priority: int | None = None,
        due_date: str | None = None,
    ) -> KanbanTask:
        """Update fields of an existing task after PII validation."""

    @abstractmethod
    def move_task(
        self,
        task_id: int,
        *,
        bucket: str | int | None = None,
        project_ref: str | int | None = None,
        done: bool | None = None,
    ) -> KanbanTask:
        """Move task to another bucket, project, and/or done state."""

    @abstractmethod
    def list_comments(self, task_id: int) -> list[KanbanComment]:
        """List comments on a task."""

    @abstractmethod
    def add_comment(self, task_id: int, text: str) -> KanbanComment:
        """Add a comment after PII validation."""

    @abstractmethod
    def set_needs_human(
        self,
        task_id: int,
        *,
        active: bool = True,
        comment: str | None = None,
        bucket: str | int | None = None,
    ) -> KanbanTask:
        """Toggle the needs-human label (and optionally comment/move)."""

    @abstractmethod
    def build_report(
        self,
        project_ref: str | int,
        *,
        since: str | None = None,
        include_done: bool = True,
    ) -> dict[str, Any]:
        """Build a structured report slice for a project."""
