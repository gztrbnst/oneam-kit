"""CLI subcommands for `oneam kanban`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from bridge.client import open_bridge
from bridge.store import BridgeError

from .config import VALID_WEBHOOK_FILTER_MODES, KanbanError, load_config
from .pii import check_pii
from .provider import format_report_markdown
from .vikunja import create_provider
from .webhook import DEFAULT_WEBHOOK_PORT, handle_webhook_event, serve_webhook, verify_signature


def _emit(data: Any, *, as_json: bool, text: str | None = None) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif text is not None:
        print(text)


def _read_utf8_stdin() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw = buf.read()
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise KanbanError("validation", f"stdin не является валидным UTF-8: {exc}") from exc
    return sys.stdin.read().lstrip("\ufeff")


def _read_text_arg(
    inline: str | None,
    file_path: str | None,
    *,
    flag_name: str,
    file_flag_name: str,
    allow_stdin: bool = False,
    default: str | None = None,
) -> str | None:
    if inline is not None and file_path is not None:
        raise KanbanError("validation", f"нельзя одновременно указывать {flag_name} и {file_flag_name}")
    if file_path is not None:
        if file_path == "-":
            return _read_utf8_stdin()
        try:
            return Path(file_path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise KanbanError("validation", f"не удалось прочитать {file_flag_name} ({file_path}): {exc}") from exc
    if inline is not None:
        if allow_stdin and inline == "-":
            return _read_utf8_stdin()
        return inline
    if allow_stdin:
        return _read_utf8_stdin()
    return default


def _load_provider(args: argparse.Namespace):
    cfg = load_config(
        provider=getattr(args, "provider", None),
        base_url=getattr(args, "url", None),
        token=getattr(args, "token", None),
        default_project=getattr(args, "default_project", None),
        needs_human_label=getattr(args, "needs_human_label", None),
        webhook_secret=getattr(args, "secret", None),
        timeout_sec=getattr(args, "timeout", None),
    )
    return cfg, create_provider(cfg)


def _format_task_line(task_dict: dict[str, Any]) -> str:
    mark = "x" if task_dict.get("done") else " "
    labels = task_dict.get("labels") or []
    lbl = f" [{', '.join(labels)}]" if labels else ""
    refs = task_dict.get("external_refs") or {}
    ref_parts = [f"{k}:{','.join(v)}" for k, v in refs.items() if v]
    ref_str = f" ({'; '.join(ref_parts)})" if ref_parts else ""
    return f"[{mark}] #{task_dict['id']} (p={task_dict.get('priority', 0)}) {task_dict['title']}{ref_str}{lbl}"


def _run_safe(args: argparse.Namespace, fn) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        return fn()
    except BridgeError:
        message = "ERROR: Bridge unavailable"
        if as_json:
            print(json.dumps({"ok": False, "error": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    except KanbanError as exc:
        if as_json:
            print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(f"OneAM kanban: {exc}", file=sys.stderr)
        return 2 if exc.category == "pii-blocked" else 1


def _cmd_health(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        result = provider.health()
        text = (
            f"OK {result['provider']} {result['version']} "
            f"({result['endpoint']}, HTTP {result['http_status']}, {result['elapsed_ms']} ms, "
            f"token={'yes' if result['token_configured'] else 'no'})"
        )
        _emit(result, as_json=args.json, text=text)
        return 0

    return _run_safe(args, _inner)


def _cmd_projects(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        projects = provider.list_projects()
        payload = {"ok": True, "projects": [p.to_dict() for p in projects]}
        lines = [
            f"#{p.id}\t{p.title}" + (f" [{p.identifier}]" if p.identifier else "")
            for p in projects
        ]
        _emit(payload, as_json=args.json, text="\n".join(lines) if lines else "(нет проектов)")
        return 0

    return _run_safe(args, _inner)


def _cmd_list(args: argparse.Namespace) -> int:
    def _inner() -> int:
        cfg, provider = _load_provider(args)
        project = args.project if args.project is not None else cfg.default_project
        done: bool | None = None
        if args.done:
            done = True
        elif args.open_only:
            done = False
        tasks = provider.list_tasks(
            project,
            label=args.label,
            done=done,
            search=args.search,
            limit=args.limit,
        )
        dicts = [t.to_dict() for t in tasks]
        lines = [_format_task_line(t) for t in dicts]
        _emit(
            {"ok": True, "count": len(dicts), "tasks": dicts},
            as_json=args.json,
            text="\n".join(lines) if lines else "(задач не найдено)",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_get(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        task = provider.get_task(args.task_id)
        comments = provider.list_comments(args.task_id) if args.comments else []
        payload: dict[str, Any] = {"ok": True, "task": task.to_dict()}
        if args.comments:
            payload["comments"] = [c.to_dict() for c in comments]
        lines = [_format_task_line(task.to_dict())]
        if task.description:
            lines.append("")
            lines.append(task.description)
        if comments:
            lines.append("")
            lines.append("Комментарии:")
            for c in comments:
                who = c.author or "user"
                lines.append(f"- #{c.id} ({who}): {c.text}")
        _emit(payload, as_json=args.json, text="\n".join(lines))
        return 0

    return _run_safe(args, _inner)


def _cmd_create(args: argparse.Namespace) -> int:
    def _inner() -> int:
        cfg, provider = _load_provider(args)
        project = args.project or cfg.default_project
        if not project:
            raise KanbanError("config", "укажите --project или ONEAM_KANBAN_PROJECT")
        description = _read_text_arg(
            args.description,
            args.description_file,
            flag_name="--description",
            file_flag_name="--description-file",
            default="",
        )
        task = provider.create_task(
            project,
            args.title,
            description=description or "",
            priority=args.priority,
            labels=args.label or None,
            due_date=args.due,
            bucket=args.bucket,
        )
        _emit(
            {"ok": True, "task": task.to_dict()},
            as_json=args.json,
            text=f"Создана задача {_format_task_line(task.to_dict())}",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_update(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        done: bool | None = None
        if args.done:
            done = True
        elif args.open_only:
            done = False
        description = _read_text_arg(
            args.description,
            args.description_file,
            flag_name="--description",
            file_flag_name="--description-file",
            default=None,
        )
        task = provider.update_task(
            args.task_id,
            title=args.title,
            description=description,
            done=done,
            priority=args.priority,
            due_date=args.due,
        )
        _emit(
            {"ok": True, "task": task.to_dict()},
            as_json=args.json,
            text=f"Обновлена задача {_format_task_line(task.to_dict())}",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_move(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        done: bool | None = None
        if args.done:
            done = True
        elif args.open_only:
            done = False
        task = provider.move_task(
            args.task_id,
            bucket=args.bucket,
            project_ref=args.project,
            done=done,
        )
        _emit(
            {"ok": True, "task": task.to_dict()},
            as_json=args.json,
            text=f"Перемещена задача {_format_task_line(task.to_dict())}",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_comment(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        text = _read_text_arg(
            args.text,
            args.text_file,
            flag_name="--text",
            file_flag_name="--text-file",
            allow_stdin=True,
        )
        comment = provider.add_comment(args.task_id, text or "")
        _emit(
            {"ok": True, "comment": comment.to_dict()},
            as_json=args.json,
            text=f"Комментарий #{comment.id} добавлен к задаче #{args.task_id}",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_needs_human(args: argparse.Namespace) -> int:
    def _inner() -> int:
        _, provider = _load_provider(args)
        comment = _read_text_arg(
            args.comment,
            args.comment_file,
            flag_name="--comment",
            file_flag_name="--comment-file",
            default=None,
        )
        task = provider.set_needs_human(
            args.task_id,
            active=not args.clear,
            comment=comment,
            bucket=args.bucket,
        )
        state = "снята" if args.clear else "поставлена"
        _emit(
            {"ok": True, "task": task.to_dict()},
            as_json=args.json,
            text=f"Метка needs-human {state}: {_format_task_line(task.to_dict())}",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_report(args: argparse.Namespace) -> int:
    def _inner() -> int:
        cfg, provider = _load_provider(args)
        project = args.project or cfg.default_project or "Work"
        report = provider.build_report(
            project,
            since=args.since,
            include_done=not args.open_only,
        )
        if args.json or args.format == "json":
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_report_markdown(report), end="")
        return 0

    return _run_safe(args, _inner)


def _cmd_pii_check(args: argparse.Namespace) -> int:
    def _inner() -> int:
        text = _read_text_arg(
            args.text,
            args.text_file,
            flag_name="--text",
            file_flag_name="--text-file",
            allow_stdin=True,
        )
        findings = check_pii({"text": text or ""})
        payload = {
            "ok": not findings,
            "clean": not findings,
            "findings": [f.to_dict() for f in findings],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif not findings:
            print("CLEAN: PII и секреты не обнаружены")
        else:
            for f in findings:
                print(f"BLOCKED [{f.rule}] {f.reason} ({f.masked})")
        return 0 if not findings else 2

    return _run_safe(args, _inner)


def _cmd_webhook_handle(args: argparse.Namespace) -> int:
    def _inner() -> int:
        cfg = load_config(
            webhook_secret=args.secret,
            webhook_filter_mode=args.filter_mode,
            webhook_ttl_sec=args.ttl,
        )
        raw = Path(args.file).read_bytes() if args.file else sys.stdin.buffer.read()
        if not verify_signature(raw, args.signature, cfg.webhook_secret):
            raise KanbanError("auth", "неверная HMAC-подпись webhook")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise KanbanError("validation", "webhook payload не является валидным JSON") from exc

        bridge = open_bridge(db=Path(args.db) if args.db else None)
        result = handle_webhook_event(
            payload,
            bridge,
            default_recipient=args.recipient,
            needs_human_label=cfg.needs_human_label,
            filter_mode=cfg.webhook_filter_mode,
            ttl_sec=cfg.webhook_ttl_sec,
        )
        _emit(
            result,
            as_json=args.json,
            text=f"{result['action']}: event={result.get('event_name', '-')} recipient={result.get('recipient', '-')}",
        )
        return 0

    return _run_safe(args, _inner)


def _cmd_webhook_serve(args: argparse.Namespace) -> int:
    def _inner() -> int:
        cfg = load_config(
            webhook_secret=args.secret,
            webhook_filter_mode=args.filter_mode,
            webhook_ttl_sec=args.ttl,
        )
        server = serve_webhook(
            host=args.host,
            port=args.port,
            db_path=Path(args.db) if args.db else None,
            default_recipient=args.recipient,
            secret=cfg.webhook_secret,
            needs_human_label=cfg.needs_human_label,
            filter_mode=cfg.webhook_filter_mode,
            ttl_sec=cfg.webhook_ttl_sec,
        )
        print(
            f"OneAM kanban webhook listening on http://{args.host}:{args.port} "
            f"(filter={cfg.webhook_filter_mode}, ttl={cfg.webhook_ttl_sec}s)",
            file=sys.stderr,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    return _run_safe(args, _inner)


def register_kanban_subparser(commands: argparse._SubParsersAction) -> None:
    kanban_parser = commands.add_parser(
        "kanban",
        help="нейтральный канбан-адаптер (Vikunja API v1 + фильтр утечек + webhook -> bridge)",
    )
    kanban_parser.add_argument("--url", help="базовый URL Vikunja (перекрывает ONEAM_KANBAN_URL)")
    kanban_parser.add_argument("--token", help="API-токен Vikunja (перекрывает ONEAM_KANBAN_TOKEN)")
    kanban_parser.add_argument("--timeout", type=float, help="таймаут HTTP-запросов в секундах")

    sub = kanban_parser.add_subparsers(dest="kanban_command", required=True)

    p_health = sub.add_parser("health", help="проверить доступность Vikunja")
    p_health.add_argument("--json", action="store_true")
    p_health.set_defaults(run=_cmd_health)

    p_projects = sub.add_parser("projects", help="список доступных проектов")
    p_projects.add_argument("--json", action="store_true")
    p_projects.set_defaults(run=_cmd_projects)

    p_list = sub.add_parser("list", help="список задач с фильтрацией")
    p_list.add_argument("--project", help="ID, identifier или имя проекта")
    p_list.add_argument("--label", help="фильтр по метке")
    state_group = p_list.add_mutually_exclusive_group()
    state_group.add_argument("--done", action="store_true", help="только выполненные")
    state_group.add_argument("--open", dest="open_only", action="store_true", help="только открытые")
    p_list.add_argument("--search", help="поисковая строка")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(run=_cmd_list)

    p_get = sub.add_parser("get", help="получить задачу по ID")
    p_get.add_argument("task_id", type=int)
    p_get.add_argument("--comments", action="store_true", help="показать комментарии")
    p_get.add_argument("--json", action="store_true")
    p_get.set_defaults(run=_cmd_get)

    p_create = sub.add_parser("create", help="создать задачу (с фильтром утечек)")
    p_create.add_argument("--project", help="ID, identifier или имя проекта")
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--description", default=None)
    p_create.add_argument("--description-file", help="путь к UTF-8 файлу с описанием (или '-' для stdin)")
    p_create.add_argument("--priority", type=int, default=0)
    p_create.add_argument("--label", action="append", default=[])
    p_create.add_argument("--due", help="срок в ISO-8601")
    p_create.add_argument("--bucket", help="колонка kanban (ID или название)")
    p_create.add_argument("--json", action="store_true")
    p_create.set_defaults(run=_cmd_create)

    p_update = sub.add_parser("update", help="обновить задачу (с фильтром утечек)")
    p_update.add_argument("task_id", type=int)
    p_update.add_argument("--title")
    p_update.add_argument("--description")
    p_update.add_argument("--description-file", help="путь к UTF-8 файлу с описанием (или '-' для stdin)")
    u_state = p_update.add_mutually_exclusive_group()
    u_state.add_argument("--done", action="store_true")
    u_state.add_argument("--open", dest="open_only", action="store_true")
    p_update.add_argument("--priority", type=int)
    p_update.add_argument("--due")
    p_update.add_argument("--json", action="store_true")
    p_update.set_defaults(run=_cmd_update)

    p_move = sub.add_parser("move", help="переместить задачу между колонками/проектами")
    p_move.add_argument("task_id", type=int)
    p_move.add_argument("--bucket", help="колонка kanban (ID или название)")
    p_move.add_argument("--project", help="целевой проект (ID или название)")
    m_state = p_move.add_mutually_exclusive_group()
    m_state.add_argument("--done", action="store_true")
    m_state.add_argument("--open", dest="open_only", action="store_true")
    p_move.add_argument("--json", action="store_true")
    p_move.set_defaults(run=_cmd_move)

    p_comment = sub.add_parser("comment", help="добавить комментарий к задаче (с фильтром утечек)")
    p_comment.add_argument("task_id", type=int)
    p_comment.add_argument("--text", help="текст комментария ('-' или без флага — UTF-8 stdin)")
    p_comment.add_argument("--text-file", "--file", dest="text_file", help="путь к UTF-8 файлу с комментарием (или '-' для stdin)")
    p_comment.add_argument("--json", action="store_true")
    p_comment.set_defaults(run=_cmd_comment)

    p_nh = sub.add_parser("needs-human", help="поставить или снять метку needs-human")
    p_nh.add_argument("task_id", type=int)
    p_nh.add_argument("--clear", action="store_true", help="снять метку")
    p_nh.add_argument("--comment", help="опциональный комментарий")
    p_nh.add_argument("--comment-file", help="путь к UTF-8 файлу с комментарием (или '-' для stdin)")
    p_nh.add_argument("--bucket", help="опционально перенести в колонку (например, 'Ждёт человека')")
    p_nh.add_argument("--json", action="store_true")
    p_nh.set_defaults(run=_cmd_needs_human)

    p_report = sub.add_parser("report", help="срез задач по проекту в Markdown или JSON")
    p_report.add_argument("--project", help="проект (по умолчанию ONEAM_KANBAN_PROJECT или Work)")
    p_report.add_argument("--since", help="фильтр по дате YYYY-MM-DD")
    p_report.add_argument("--open-only", action="store_true", help="исключить выполненные")
    p_report.add_argument("--format", choices=("md", "json"), default="md")
    p_report.add_argument("--json", action="store_true")
    p_report.set_defaults(run=_cmd_report)

    p_pii = sub.add_parser("check-text", help="проверить текст через фильтр утечек")
    p_pii.add_argument("--text", help="текст для проверки ('-' или без флага — UTF-8 stdin)")
    p_pii.add_argument("--text-file", "--file", dest="text_file", help="путь к UTF-8 файлу для проверки (или '-' для stdin)")
    p_pii.add_argument("--json", action="store_true")
    p_pii.set_defaults(run=_cmd_pii_check)

    p_wh = sub.add_parser("webhook-handle", help="обработать JSON-вебхук Vikunja и разбудить bridge")
    p_wh.add_argument("--file", help="путь к JSON-файлу (иначе stdin)")
    p_wh.add_argument("--recipient", default="coordinator", help="получатель в session-bridge по умолчанию")
    p_wh.add_argument("--db", help="путь к SQLite-базе session-bridge")
    p_wh.add_argument("--signature", help="заголовок X-Vikunja-Signature")
    p_wh.add_argument("--secret", help="секрет HMAC (перекрывает ONEAM_KANBAN_WEBHOOK_SECRET)")
    p_wh.add_argument(
        "--filter-mode",
        choices=VALID_WEBHOOK_FILTER_MODES,
        help="режим фильтрации событий (targeted/strict/all; по умолчанию targeted или ONEAM_KANBAN_WEBHOOK_FILTER)",
    )
    p_wh.add_argument(
        "--ttl",
        type=int,
        help="TTL webhook-уведомлений в секундах (0 = без TTL; по умолчанию 86400 или ONEAM_KANBAN_WEBHOOK_TTL_SEC)",
    )
    p_wh.add_argument("--json", action="store_true")
    p_wh.set_defaults(run=_cmd_webhook_handle)

    p_ws = sub.add_parser("webhook-serve", help="запустить локальный HTTP-приёмник вебхуков Vikunja")
    p_ws.add_argument("--host", default="127.0.0.1")
    p_ws.add_argument("--port", type=int, default=DEFAULT_WEBHOOK_PORT, help=f"порт (по умолчанию {DEFAULT_WEBHOOK_PORT})")
    p_ws.add_argument("--recipient", default="coordinator")
    p_ws.add_argument("--db", help="путь к SQLite-базе session-bridge")
    p_ws.add_argument("--secret", help="секрет HMAC (перекрывает ONEAM_KANBAN_WEBHOOK_SECRET)")
    p_ws.add_argument(
        "--filter-mode",
        choices=VALID_WEBHOOK_FILTER_MODES,
        help="режим фильтрации событий (targeted/strict/all; по умолчанию targeted или ONEAM_KANBAN_WEBHOOK_FILTER)",
    )
    p_ws.add_argument(
        "--ttl",
        type=int,
        help="TTL webhook-уведомлений в секундах (0 = без TTL; по умолчанию 86400 или ONEAM_KANBAN_WEBHOOK_TTL_SEC)",
    )
    p_ws.set_defaults(run=_cmd_webhook_serve)
