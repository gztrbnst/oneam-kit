"""Vikunja REST API v1 provider implementation for oneam kanban."""

from __future__ import annotations

import json
import socket
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .config import KanbanConfig, KanbanError, sanitize_detail, strip_url_credentials
from .pii import assert_no_pii
from .provider import (
    KanbanComment,
    KanbanLabel,
    KanbanProject,
    KanbanProvider,
    KanbanTask,
    extract_external_refs,
)


def _clean_date(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if value.startswith("0001-01-01"):
        return ""
    return value


def _parse_project(raw: dict[str, Any]) -> KanbanProject:
    return KanbanProject(
        id=int(raw.get("id") or 0),
        title=str(raw.get("title") or "").strip(),
        identifier=str(raw.get("identifier") or "").strip(),
        description=str(raw.get("description") or "").strip(),
        is_archived=bool(raw.get("is_archived", False)),
    )


def _parse_label(raw: dict[str, Any]) -> KanbanLabel:
    return KanbanLabel(
        id=int(raw.get("id") or 0),
        title=str(raw.get("title") or "").strip(),
        hex_color=str(raw.get("hex_color") or "").strip(),
    )


def _parse_comment(raw: dict[str, Any], task_id: int) -> KanbanComment:
    author_obj = raw.get("author")
    if isinstance(author_obj, dict):
        author = str(author_obj.get("username") or author_obj.get("name") or "").strip()
    else:
        author = str(author_obj or "").strip()
    return KanbanComment(
        id=int(raw.get("id") or 0),
        task_id=task_id,
        text=str(raw.get("comment") or "").strip(),
        author=author,
        created=_clean_date(raw.get("created")),
    )


def _parse_task(raw: dict[str, Any]) -> KanbanTask:
    title = str(raw.get("title") or "").strip()
    description = str(raw.get("description") or "")
    raw_labels = raw.get("labels") or []
    labels: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, dict) and item.get("title"):
                labels.append(str(item["title"]).strip())
            elif isinstance(item, str) and item.strip():
                labels.append(item.strip())
    return KanbanTask(
        id=int(raw.get("id") or 0),
        project_id=int(raw.get("project_id") or 0),
        title=title,
        description=description,
        done=bool(raw.get("done", False)),
        priority=int(raw.get("priority") or 0),
        bucket_id=int(raw.get("bucket_id") or 0),
        due_date=_clean_date(raw.get("due_date")),
        labels=tuple(labels),
        external_refs=extract_external_refs(title, description),
        created=_clean_date(raw.get("created")),
        updated=_clean_date(raw.get("updated")),
        done_at=_clean_date(raw.get("done_at")),
    )


class VikunjaProvider(KanbanProvider):
    """KanbanProvider backed by Vikunja REST API v1."""

    def __init__(self, config: KanbanConfig) -> None:
        self.config = config

    def _api_base(self) -> str:
        url = (self.config.base_url or "").rstrip("/")
        if not url:
            raise KanbanError(
                "config",
                "не задан URL Vikunja (ONEAM_KANBAN_URL / ~/.config/oneam/kanban.env)",
            )
        if url.endswith("/api/v1"):
            return url
        return f"{url}/api/v1"

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        require_auth: bool = True,
    ) -> tuple[int, Any, int]:
        if require_auth and not self.config.token:
            raise KanbanError(
                "auth",
                "не задан API-токен Vikunja (ONEAM_KANBAN_TOKEN / ~/.config/oneam/kanban.env)",
            )
        base = self._api_base()
        url = f"{base}{path}"
        if query:
            filtered = {k: v for k, v in query.items() if v is not None and v != ""}
            if filtered:
                url = f"{url}?{urlencode(filtered)}"

        headers = {"Accept": "application/json"}
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req = Request(url, data=data, headers=headers, method=method.upper())
        started = time.monotonic()
        try:
            with urlopen(req, timeout=self.config.timeout_sec) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read()
        except HTTPError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                err_body = ""
            detail = self._extract_error_message(err_body) or exc.reason or f"HTTP {exc.code}"
            category = "auth" if exc.code in (401, 403) else ("not-found" if exc.code == 404 else "http")
            raise KanbanError(category, f"{detail} ({elapsed_ms} ms)", http_status=exc.code) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise KanbanError("timeout", f"таймаут запроса к {strip_url_credentials(url)}") from exc
        except URLError as exc:
            raise KanbanError("network", f"не удалось подключиться к {strip_url_credentials(url)}: {exc.reason}") from exc

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not raw:
            return status, None, elapsed_ms
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise KanbanError("protocol", f"сервер вернул невалидный JSON ({status})", http_status=status) from exc
        return status, parsed, elapsed_ms

    @staticmethod
    def _extract_error_message(body: str) -> str:
        if not body:
            return ""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and parsed.get("message"):
                return sanitize_detail(str(parsed["message"]))
        except ValueError:
            pass
        return sanitize_detail(body, limit=250)

    def health(self) -> dict[str, Any]:
        status, data, elapsed_ms = self._request("GET", "/info", require_auth=False)
        info = data if isinstance(data, dict) else {}
        return {
            "ok": True,
            "provider": "vikunja",
            "endpoint": strip_url_credentials(self._api_base()),
            "http_status": status,
            "elapsed_ms": elapsed_ms,
            "version": info.get("version") or "unknown",
            "token_configured": bool(self.config.token),
        }

    def list_projects(self) -> list[KanbanProject]:
        _, data, _ = self._request("GET", "/projects", query={"per_page": 100})
        if not isinstance(data, list):
            return []
        return [_parse_project(item) for item in data if isinstance(item, dict)]

    def resolve_project(self, project_ref: str | int) -> KanbanProject:
        projects = self.list_projects()
        ref_str = str(project_ref).strip()
        if not ref_str:
            raise KanbanError("config", "не указан проект")
        if ref_str.isdigit():
            target_id = int(ref_str)
            for proj in projects:
                if proj.id == target_id:
                    return proj
        folded = ref_str.casefold()
        for proj in projects:
            if proj.title.casefold() == folded or (proj.identifier and proj.identifier.casefold() == folded):
                return proj
        available = ", ".join(f"{p.title} (#{p.id})" for p in projects[:10]) or "нет доступных проектов"
        raise KanbanError("not-found", f"проект {project_ref!r} не найден (доступны: {available})")

    def _list_labels(self) -> list[KanbanLabel]:
        _, data, _ = self._request("GET", "/labels", query={"per_page": 200})
        if not isinstance(data, list):
            return []
        return [_parse_label(item) for item in data if isinstance(item, dict)]

    def _ensure_label(self, title: str, *, hex_color: str = "e67e22") -> KanbanLabel:
        clean = title.strip()
        if not clean:
            raise KanbanError("validation", "имя метки не может быть пустым")
        for existing in self._list_labels():
            if existing.title.casefold() == clean.casefold():
                return existing
        _, created, _ = self._request(
            "PUT",
            "/labels",
            body={"title": clean, "hex_color": hex_color},
        )
        if not isinstance(created, dict):
            raise KanbanError("protocol", f"не удалось создать метку {clean!r}")
        return _parse_label(created)

    def _attach_label(self, task_id: int, label_title: str) -> None:
        label = self._ensure_label(label_title)
        self._request("PUT", f"/tasks/{task_id}/labels", body={"label_id": label.id})

    def _detach_label(self, task_id: int, label_title: str) -> None:
        folded = label_title.strip().casefold()
        for existing in self._list_labels():
            if existing.title.casefold() == folded:
                try:
                    self._request("DELETE", f"/tasks/{task_id}/labels/{existing.id}")
                except KanbanError as exc:
                    if exc.http_status != 404:
                        raise
                return

    def _find_kanban_view_and_bucket(
        self, project_id: int, bucket_ref: str | int
    ) -> tuple[int | None, int]:
        ref_str = str(bucket_ref).strip()
        _, views, _ = self._request("GET", f"/projects/{project_id}/views")
        view_id: int | None = None
        if isinstance(views, list):
            for view in views:
                if isinstance(view, dict) and view.get("view_kind") == "kanban":
                    view_id = int(view.get("id") or 0) or None
                    break
            if view_id is None and views and isinstance(views[0], dict):
                view_id = int(views[0].get("id") or 0) or None

        if view_id is not None:
            _, buckets, _ = self._request("GET", f"/projects/{project_id}/views/{view_id}/buckets")
            if isinstance(buckets, list):
                if ref_str.isdigit():
                    target_id = int(ref_str)
                    for b in buckets:
                        if isinstance(b, dict) and int(b.get("id") or 0) == target_id:
                            return view_id, target_id
                folded = ref_str.casefold()
                for b in buckets:
                    if isinstance(b, dict) and str(b.get("title") or "").strip().casefold() == folded:
                        return view_id, int(b.get("id") or 0)
                available = ", ".join(
                    f"{b.get('title')} (#{b.get('id')})" for b in buckets if isinstance(b, dict)
                )
                raise KanbanError("not-found", f"колонка {bucket_ref!r} не найдена (доступны: {available})")

        if ref_str.isdigit():
            return None, int(ref_str)
        raise KanbanError("not-found", f"не удалось найти kanban-колонку {bucket_ref!r} в проекте #{project_id}")

    def list_tasks(
        self,
        project_ref: str | int | None = None,
        *,
        label: str | None = None,
        done: bool | None = None,
        search: str | None = None,
        limit: int = 50,
    ) -> list[KanbanTask]:
        target_limit = max(1, int(limit))
        per_page = min(max(target_limit, 50), 200)
        if isinstance(project_ref, int) and not isinstance(project_ref, bool):
            path = f"/projects/{project_ref}/tasks"
        elif project_ref is not None:
            project = self.resolve_project(project_ref)
            path = f"/projects/{project.id}/tasks"
        else:
            path = "/tasks/all"

        folded = label.strip().casefold() if label else None
        collected: list[KanbanTask] = []
        max_pages = 20
        for page in range(1, max_pages + 1):
            query: dict[str, Any] = {"per_page": per_page, "page": page}
            if search:
                query["s"] = search
            _, data, _ = self._request("GET", path, query=query)
            if not isinstance(data, list) or not data:
                break

            page_tasks = [_parse_task(item) for item in data if isinstance(item, dict)]
            for task in page_tasks:
                if done is not None and task.done is not done:
                    continue
                if folded and not any(lbl.casefold() == folded for lbl in task.labels):
                    continue
                collected.append(task)
                if len(collected) >= target_limit:
                    return collected[:target_limit]

            if len(data) < per_page:
                break

        return collected[:target_limit]

    def get_task(self, task_id: int) -> KanbanTask:
        _, data, _ = self._request("GET", f"/tasks/{int(task_id)}")
        if not isinstance(data, dict):
            raise KanbanError("protocol", f"некорректный ответ для задачи #{task_id}")
        return _parse_task(data)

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
        clean_title = title.strip()
        if not clean_title:
            raise KanbanError("validation", "заголовок задачи не может быть пустым")
        assert_no_pii({"title": clean_title, "description": description})

        project = self.resolve_project(project_ref)
        payload: dict[str, Any] = {
            "title": clean_title,
            "description": description,
            "priority": int(priority),
        }
        if due_date:
            payload["due_date"] = due_date

        _, created, _ = self._request("PUT", f"/projects/{project.id}/tasks", body=payload)
        if not isinstance(created, dict):
            raise KanbanError("protocol", "Vikunja не вернула созданную задачу")
        task = _parse_task(created)

        if labels:
            for lbl in labels:
                if lbl and lbl.strip():
                    self._attach_label(task.id, lbl.strip())
        if bucket is not None:
            self.move_task(task.id, bucket=bucket)
        if labels or bucket is not None:
            return self.get_task(task.id)
        return task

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
        assert_no_pii({"title": title, "description": description})
        _, current_raw, _ = self._request("GET", f"/tasks/{int(task_id)}")
        if not isinstance(current_raw, dict):
            raise KanbanError("protocol", f"не удалось прочитать задачу #{task_id}")

        payload = dict(current_raw)
        if title is not None:
            clean_title = title.strip()
            if not clean_title:
                raise KanbanError("validation", "заголовок задачи не может быть пустым")
            payload["title"] = clean_title
        if description is not None:
            payload["description"] = description
        if done is not None:
            payload["done"] = bool(done)
        if priority is not None:
            payload["priority"] = int(priority)
        if due_date is not None:
            payload["due_date"] = due_date

        _, updated, _ = self._request("POST", f"/tasks/{int(task_id)}", body=payload)
        if not isinstance(updated, dict):
            raise KanbanError("protocol", f"не удалось обновить задачу #{task_id}")
        return _parse_task(updated)

    def move_task(
        self,
        task_id: int,
        *,
        bucket: str | int | None = None,
        project_ref: str | int | None = None,
        done: bool | None = None,
    ) -> KanbanTask:
        _, current_raw, _ = self._request("GET", f"/tasks/{int(task_id)}")
        if not isinstance(current_raw, dict):
            raise KanbanError("protocol", f"не удалось прочитать задачу #{task_id}")
        target_project_id = int(current_raw.get("project_id") or 0)

        changed = False
        payload = dict(current_raw)
        if project_ref is not None:
            project = self.resolve_project(project_ref)
            payload["project_id"] = project.id
            target_project_id = project.id
            changed = True
        if done is not None:
            payload["done"] = bool(done)
            changed = True

        if changed:
            self._request("POST", f"/tasks/{int(task_id)}", body=payload)

        if bucket is not None:
            view_id, bucket_id = self._find_kanban_view_and_bucket(target_project_id, bucket)
            if view_id is not None:
                self._request(
                    "POST",
                    f"/projects/{target_project_id}/views/{view_id}/buckets/{bucket_id}/tasks",
                    body={"task_id": int(task_id), "bucket_id": bucket_id},
                )
            else:
                payload["bucket_id"] = bucket_id
                self._request("POST", f"/tasks/{int(task_id)}", body=payload)

        return self.get_task(task_id)

    def list_comments(self, task_id: int) -> list[KanbanComment]:
        _, data, _ = self._request("GET", f"/tasks/{int(task_id)}/comments")
        if not isinstance(data, list):
            return []
        return [_parse_comment(item, int(task_id)) for item in data if isinstance(item, dict)]

    def add_comment(self, task_id: int, text: str) -> KanbanComment:
        clean = text.strip()
        if not clean:
            raise KanbanError("validation", "текст комментария не может быть пустым")
        assert_no_pii({"comment": clean})
        _, created, _ = self._request(
            "PUT",
            f"/tasks/{int(task_id)}/comments",
            body={"comment": clean},
        )
        if not isinstance(created, dict):
            raise KanbanError("protocol", f"не удалось добавить комментарий к задаче #{task_id}")
        return _parse_comment(created, int(task_id))

    def set_needs_human(
        self,
        task_id: int,
        *,
        active: bool = True,
        comment: str | None = None,
        bucket: str | int | None = None,
    ) -> KanbanTask:
        if comment:
            assert_no_pii({"comment": comment})
        label_name = self.config.needs_human_label
        if active:
            self._attach_label(int(task_id), label_name)
        else:
            self._detach_label(int(task_id), label_name)
        if bucket is not None:
            self.move_task(int(task_id), bucket=bucket)
        if comment:
            self.add_comment(int(task_id), comment)
        return self.get_task(int(task_id))

    def build_report(
        self,
        project_ref: str | int,
        *,
        since: str | None = None,
        include_done: bool = True,
    ) -> dict[str, Any]:
        project = self.resolve_project(project_ref)
        tasks = self.list_tasks(project.id, limit=200)
        since_prefix = since.strip() if since else ""

        filtered: list[KanbanTask] = []
        for task in tasks:
            if not include_done and task.done:
                continue
            if since_prefix:
                stamp = task.done_at or task.updated or task.created
                if stamp and stamp[: len(since_prefix)] < since_prefix:
                    continue
            filtered.append(task)

        needs_human_folded = self.config.needs_human_label.casefold()
        needs_human_items: list[dict[str, Any]] = []
        open_items: list[dict[str, Any]] = []
        done_items: list[dict[str, Any]] = []

        for task in filtered:
            item = task.to_dict()
            if task.done:
                done_items.append(item)
            elif any(lbl.casefold() == needs_human_folded for lbl in task.labels):
                needs_human_items.append(item)
            else:
                open_items.append(item)

        return {
            "ok": True,
            "project": project.to_dict(),
            "since": since_prefix or None,
            "counts": {
                "total": len(filtered),
                "open": len(open_items) + len(needs_human_items),
                "done": len(done_items),
                "needs_human": len(needs_human_items),
            },
            "needs_human": needs_human_items,
            "open": open_items,
            "done": done_items,
        }


def create_provider(config: KanbanConfig) -> KanbanProvider:
    if config.provider == "vikunja":
        return VikunjaProvider(config)
    raise KanbanError("config", f"неподдерживаемый провайдер канбана: {config.provider!r}")
