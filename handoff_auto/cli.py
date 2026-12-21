"""CLI registration for `oneam handoff auto`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .adapters import list_registered_adapters, submit_handoff_delta
from .core import run_auto_handoff, run_prune_pending_archives
from .models import DEFAULT_IDLE_MINUTES


def _nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("ожидалось неотрицательное целое число")
    return parsed


def cmd_handoff_auto(args: argparse.Namespace) -> int:
    if args.dry_run and args.apply:
        print("OneAM handoff auto: нельзя одновременно указать --dry-run и --apply", file=sys.stderr)
        return 2

    adapter_names: list[str] | None = None
    if args.adapters:
        adapter_names = [item.strip() for item in args.adapters.split(",") if item.strip()]

    try:
        report = run_auto_handoff(
            idle_minutes=args.idle_minutes,
            apply=bool(args.apply),
            no_archive=bool(args.no_archive),
            projects=args.project,
            adapter_names=adapter_names,
            state_file=args.state_file,
            pending_archive_file=args.pending_file,
            rig_url=args.rig_url,
            rig_model=args.rig_model,
            timeout_sec=args.timeout,
        )
    except ValueError as exc:
        print(f"OneAM handoff auto: {exc}", file=sys.stderr)
        return 2

    payload = report.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"OneAM handoff auto [{report.mode}] · idle>={report.idle_minutes}m · "
            f"адаптеры: {', '.join(report.adapters_checked) or 'нет'}"
        )
        if report.adapters_unavailable:
            print(f"Недоступны: {', '.join(report.adapters_unavailable)}")
        print(
            f"Найдено сессий: {report.sessions_found} · "
            f"проектов к обновлению: {len(report.projects)} · "
            f"обновлено handoff: {report.handed_off} · "
            f"архивировано чатов: {report.archived}"
            + (f" · отложено в pending-archive: {report.deferred}" if report.deferred else "")
        )
        if report.skipped_counts:
            skipped_str = ", ".join(f"{k}={v}" for k, v in sorted(report.skipped_counts.items()))
            print(f"Пропущено: {skipped_str}")
        for proj in report.projects:
            adapters_list = sorted({s["adapter"] for s in proj.sessions})
            status = (
                f"записан ({proj.handoff_bytes} байт)"
                if proj.handoff_written
                else ("план" if report.mode == "dry-run" else f"ошибка: {proj.error}")
            )
            print(
                f"  - {proj.slug} [{', '.join(adapters_list)}] ({len(proj.sessions)} сесс.) → "
                f"{status} ({proj.target_path})"
            )
            if any(vars(proj.digest).values()):
                print(
                    f"    дайджест: отброшено реплик {proj.digest.dropped_messages}, "
                    f"сокращено {proj.digest.shortened_messages}, "
                    f"пропущено сессий {proj.digest.skipped_sessions}"
                )
            if proj.archived_sessions:
                print(f"    архивировано: {', '.join(proj.archived_sessions)}")
            for deferred in proj.deferred_sessions:
                print(f"    отложено (pending-archive): {deferred['session']} ({deferred['reason']})")
            for unarch in proj.unarchived_sessions:
                print(f"    не архивировано: {unarch['session']} ({unarch['reason']})")
        if report.errors:
            print(f"Ошибок: {len(report.errors)}", file=sys.stderr)
            for err in report.errors:
                print(f"  ! [{err.get('stage')}] {err.get('error')}", file=sys.stderr)
    return 1 if report.errors else 0


def cmd_handoff_prune(args: argparse.Namespace) -> int:
    adapter_names: list[str] | None = None
    if args.adapters:
        adapter_names = [item.strip() for item in args.adapters.split(",") if item.strip()]

    try:
        report = run_prune_pending_archives(
            dry_run=bool(args.dry_run),
            adapter_names=adapter_names,
            pending_archive_file=args.pending_file,
        )
    except ValueError as exc:
        print(f"OneAM handoff prune: {exc}", file=sys.stderr)
        return 2

    payload = report.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"OneAM handoff prune [{report.mode}] · адаптеры: {', '.join(report.adapters_checked) or 'нет'}"
        )
        print(
            f"Проверено: {report.checked} · архивировано: {report.archived} · "
            f"возобновлено пользователем: {report.skipped_reopened} · "
            f"уже архивировано: {report.skipped_already_archived} · "
            f"осталось в очереди: {report.remaining}"
        )
        if report.errors:
            print(f"Ошибок: {len(report.errors)}", file=sys.stderr)
            for err in report.errors:
                print(f"  ! [{err.get('stage')}] {err.get('error')}", file=sys.stderr)
    return 1 if report.errors else 0


def cmd_handoff_adapters(args: argparse.Namespace) -> int:
    from .adapters import build_adapters

    items = [
        {"name": adapter.name, "available": adapter.is_available()}
        for adapter in build_adapters()
    ]
    if args.json:
        print(json.dumps({"adapters": items}, ensure_ascii=False, indent=2))
    else:
        for item in items:
            state = "OK" if item["available"] else "unavailable"
            print(f"{item['name']:14s} {state}")
    return 0


def cmd_owner(args):
    """Read the current revision, or publish a prepared owner handoff conditionally."""
    import hashlib
    import time
    from .core import (
        _lane, _lane_target, _publish_lanes, _read_buffer,
        append_session_log, load_auto_config, resolve_handoff_target,
        resolve_session_slug, write_project_handoff,
    )
    from .models import IdleSession

    cfg = load_auto_config()
    sess = IdleSession("manual", "manual-" + args.owner, str(Path.cwd()), time.time())
    slug = resolve_session_slug(sess, cfg)
    if not slug or args.owner not in cfg.lanes.get(slug, ()):
        print("Для этой папки и исполнителя нет отдельной сводки.", file=sys.stderr)
        return 2
    actual = _lane(cfg, slug, sess)
    if actual != "project" and actual != args.owner:
        print("Рабочее дерево другого исполнителя.", file=sys.stderr)
        return 2
    shared = resolve_handoff_target(cfg, slug)
    target = _lane_target(shared, args.owner)
    try:
        old = _read_buffer(target)
        revision = hashlib.sha256(old.encode()).hexdigest() if old is not None else "new"
        if args.file is None:
            print(json.dumps({"path": str(target.path), "revision": revision}, ensure_ascii=False))
            return 0
        if args.revision != revision:
            print("Перечитайте текущую версию и укажите её --revision.", file=sys.stderr)
            return 1
        text = args.file.read_text(encoding="utf-8-sig")
        size = write_project_handoff(target, text, max_bytes=cfg.max_bytes,
                                     latest_activity=sess.updated_at, expected=old,
                                     publish=lambda: _publish_lanes(cfg, shared))
        if not size:
            raise ValueError("Поздняя версия сохранена только в архиве.")
        append_session_log(target, [(None, sess)], text, owner=args.owner)
        print(f"{target.path} ({size} bytes)")
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def register_handoff_subparser(subparsers: argparse._SubParsersAction) -> None:
    handoff_parser = subparsers.add_parser(
        "handoff",
        help="кросс-агентный авто-хэндофф и архивация холодных сессий",
    )
    handoff_sub = handoff_parser.add_subparsers(dest="handoff_command", required=True)

    owner = handoff_sub.add_parser("owner", help="проверить версию или записать сводку исполнителя")
    owner.add_argument("owner")
    owner.add_argument("--file", type=Path)
    owner.add_argument("--revision")
    owner.set_defaults(run=cmd_owner)

    auto_parser = handoff_sub.add_parser(
        "auto",
        help="собрать холодные сессии по проектам, обновить handoff и заархивировать чаты",
    )
    auto_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="только показать план без генерации handoff и архивации (режим по умолчанию без --apply)",
    )
    auto_parser.add_argument(
        "--apply",
        action="store_true",
        help="сгенерировать/обновить проектные handoff и заархивировать обработанные сессии",
    )
    auto_parser.add_argument(
        "--no-archive",
        action="store_true",
        help="обновить handoff без архивации исходных чатов в клиентах",
    )
    auto_parser.add_argument(
        "--project",
        action="append",
        default=None,
        metavar="SLUG",
        help="ограничить обработку указанным проектным слагом (можно повторять)",
    )
    auto_parser.add_argument(
        "--idle-minutes",
        type=_nonnegative_int,
        default=DEFAULT_IDLE_MINUTES,
        help=f"минимальный простой сессии в минутах (по умолчанию {DEFAULT_IDLE_MINUTES})",
    )
    auto_parser.add_argument(
        "--adapters",
        default=None,
        help=f"список адаптеров через запятую (по умолчанию все: {', '.join(list_registered_adapters())})",
    )
    auto_parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="путь к state.json для идемпотентного учёта обработанных сессий",
    )
    auto_parser.add_argument(
        "--pending-file",
        type=Path,
        default=None,
        help="путь к pending-archive.json для отложенной архивации сессий",
    )
    auto_parser.add_argument("--rig-url", default=None, help="переопределить URL локальной модели рига")
    auto_parser.add_argument("--rig-model", default=None, help="переопределить модель рига")
    auto_parser.add_argument("--timeout", type=float, default=None, help="таймаут LLM-запроса в секундах")
    auto_parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    auto_parser.set_defaults(run=cmd_handoff_auto)

    adapters_parser = handoff_sub.add_parser(
        "adapters",
        help="показать зарегистрированные адаптеры сессий и их доступность",
    )
    adapters_parser.add_argument("--json", action="store_true")
    adapters_parser.set_defaults(run=cmd_handoff_adapters)

    prune_parser = handoff_sub.add_parser(
        "prune",
        help="заархивировать отложенные сессии из pending-archive.json (без вызова LLM)",
    )
    prune_parser.add_argument(
        "--adapters",
        default=None,
        help=f"список адаптеров через запятую (по умолчанию все: {', '.join(list_registered_adapters())})",
    )
    prune_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="только показать план без архивации и изменения pending-archive.json",
    )
    prune_parser.add_argument(
        "--pending-file",
        type=Path,
        default=None,
        help="путь к pending-archive.json",
    )
    prune_parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    prune_parser.set_defaults(run=cmd_handoff_prune)

    push_parser = handoff_sub.add_parser(
        "push",
        help="принять дельту веб-чата (Gemini/ChatGPT) в inbox авто-хэндоффа",
    )
    push_parser.add_argument("--project", required=True, help="slug проекта (например, oneam)")
    push_parser.add_argument(
        "--source",
        default="web-chat",
        help="источник сессии (например, gemini-web, chatgpt-web)",
    )
    push_parser.add_argument("--summary", required=True, help="краткие итоги сессии")
    push_parser.add_argument(
        "--decisions",
        action="append",
        default=None,
        help="принятое решение (можно повторять или передать многострочно)",
    )
    push_parser.add_argument(
        "--next-step",
        action="append",
        default=None,
        help="следующий шаг (можно повторять или передать многострочно)",
    )
    push_parser.add_argument("--title", default=None, help="короткий заголовок сессии")
    push_parser.add_argument("--session-id", default=None, help="явный ID дельты")
    push_parser.add_argument(
        "--merge-now",
        action="store_true",
        help="сразу запустить слияние inbox в handoff проекта через oneam handoff auto --apply",
    )
    push_parser.add_argument("--json", action="store_true", help="вывести результат в JSON")
    push_parser.set_defaults(run=cmd_handoff_push)


def cmd_handoff_push(args: argparse.Namespace) -> int:
    try:
        result = submit_handoff_delta(
            project=args.project,
            source=args.source,
            summary=args.summary,
            decisions=args.decisions,
            next_step=args.next_step,
            title=args.title,
            session_id=args.session_id,
        )
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"OneAM handoff push: {exc}", file=sys.stderr)
        return 2

    merge_report = None
    if args.merge_now:
        report = run_auto_handoff(
            idle_minutes=0,
            apply=True,
            projects=[result["project"]],
            adapter_names=["push"],
        )
        merge_report = report.to_dict()
        result["merge"] = merge_report

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"OneAM handoff push: сохранено {result['id']} → {result['project']} ({result['source']})")
        if merge_report is not None:
            status = "OK" if merge_report.get("ok") else "ошибки"
            print(f"  слияние: {status}, обновлено handoff: {merge_report.get('handed_off', 0)}")
    if merge_report is not None and not merge_report.get("ok"):
        return 1
    return 0
