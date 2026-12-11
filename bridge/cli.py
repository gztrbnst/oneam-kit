"""CLI subcommands for `oneam bridge` (session-bridge 2.0)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .ext_adapter import pull_from_oneam_bridge, push_to_oneam_bridge
from .store import (
    DEFAULT_BUDGET,
    DEFAULT_SESSION_TTL_SEC,
    VALID_HARNESSES,
    VALID_KINDS,
    BridgeError,
    SessionBridge,
    format_delivery_context,
)


def _open_bridge(args: argparse.Namespace) -> SessionBridge:
    return SessionBridge(db_path=args.db)


def _emit(payload: object, *, as_json: bool) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=None if as_json else 2))
    return 0


def _fail(err: Exception, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
    else:
        print(f"OneAM bridge: {err}", file=sys.stderr)
    return 1


def _resolve_actor(explicit: str | None) -> str:
    env_actor = os.environ.get("ONEAM_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    if env_actor and explicit and explicit != env_actor:
        raise BridgeError("нельзя подменять идентификатор вызывающей сессии (--from/--actor не совпадает с env)")
    actor = explicit or env_actor
    if not actor:
        raise BridgeError("укажите --from/--actor или задайте ONEAM_SESSION_ID")
    return actor


def cmd_register(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        record = bridge.register_session(
            args.session,
            harness=args.harness,
            role=args.role,
            workspace=str((args.workspace or Path.cwd()).expanduser().resolve()),
            pid=args.pid,
            transcript=args.transcript,
            ttl_sec=args.ttl,
        )
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(record, as_json=args.json)


def cmd_list(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        sessions = bridge.list_sessions(include_stale=args.all)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit({"sessions": sessions}, as_json=args.json)


def cmd_send(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        sender = _resolve_actor(args.sender)
        record = bridge.enqueue(
            sender=sender,
            recipient=args.to,
            message=args.message,
            summary=args.summary or "",
            kind=args.kind,
            topic=args.topic,
            revision=args.revision,
            supersedes=args.supersedes,
            expires_at=args.expires_at,
            idempotency_key=args.idempotency_key,
        )
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(record, as_json=args.json)


def cmd_offer(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        messages = bridge.offer(args.to, budget=args.budget)
        stops = bridge.active_stops(args.to)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    if args.context_only:
        text = format_delivery_context(messages)
        if text:
            print(text)
        return 0
    return _emit({"messages": messages, "stops": stops}, as_json=args.json)


def cmd_ack(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        evidence = {"note": args.evidence} if args.evidence else None
        record = bridge.acknowledge(args.to, args.id, evidence=evidence)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(record, as_json=args.json)


def cmd_stops(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        stops = bridge.active_stops(args.to)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit({"stops": stops}, as_json=args.json)


def cmd_status(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        actor = _resolve_actor(args.actor)
        rows = bridge.status(actor, recipient=args.to, message_id=args.id)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit({"messages": rows}, as_json=args.json)


def cmd_cancel(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        actor = _resolve_actor(args.actor)
        record = bridge.cancel(actor, args.id, args.reason)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(record, as_json=args.json)


def cmd_ext_pull(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        result = pull_from_oneam_bridge(
            bridge,
            recipient=args.to,
            direction=args.direction,
            status=args.status,
            limit=args.limit,
        )
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(result, as_json=args.json)


def cmd_ext_push(args: argparse.Namespace) -> int:
    try:
        result = push_to_oneam_bridge(
            direction=args.direction,
            title=args.title,
            summary=args.summary,
            action=args.action,
            done=args.done,
            idempotency_key=args.idempotency_key,
        )
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(result, as_json=args.json)


def _add_db_and_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", type=Path, help="путь к SQLite-файлу session-bridge")
    parser.add_argument("--json", action="store_true", help="компактный JSON-вывод")


def register_bridge_subparser(subparsers: argparse._SubParsersAction) -> None:
    bridge_parser = subparsers.add_parser("bridge", help="межсессионная шина session-bridge 2.0 (SQLite + опциональный oneam-bridge)")
    bridge_sub = bridge_parser.add_subparsers(dest="bridge_command", required=True)

    reg = bridge_sub.add_parser("register", help="зарегистрировать или обновить heartbeat сессии")
    _add_db_and_json(reg)
    reg.add_argument("--session", required=True, help="идентификатор сессии")
    reg.add_argument("--harness", choices=VALID_HARNESSES, default="other")
    reg.add_argument("--role", default="worker")
    reg.add_argument("--workspace", type=Path)
    reg.add_argument("--pid", type=int)
    reg.add_argument("--transcript")
    reg.add_argument("--ttl", type=int, default=DEFAULT_SESSION_TTL_SEC)
    reg.set_defaults(run=cmd_register)

    lst = bridge_sub.add_parser("list", help="список активных сессий")
    _add_db_and_json(lst)
    lst.add_argument("--all", action="store_true", help="включать устаревшие (stale) сессии")
    lst.set_defaults(run=cmd_list)

    snd = bridge_sub.add_parser("send", help="поставить сообщение в управляемую очередь")
    _add_db_and_json(snd)
    snd.add_argument("--from", dest="sender", help="ID отправителя (или из ONEAM_SESSION_ID)")
    snd.add_argument("--to", required=True, help="ID получателя")
    snd.add_argument("--message", required=True, help="текст сообщения (1..12000 симв.)")
    snd.add_argument("--summary", default="", help="краткая тема (до 180 симв.)")
    snd.add_argument("--kind", choices=VALID_KINDS, default="task")
    snd.add_argument("--topic", help="явный ключ темы для ревизий")
    snd.add_argument("--revision", type=int, help="положительный номер ревизии")
    snd.add_argument("--supersedes", help="ID собственной более ранней ревизии")
    snd.add_argument("--expires-at", help="ISO-8601 с timezone (только для task/status)")
    snd.add_argument("--idempotency-key", help="ключ идемпотентности")
    snd.set_defaults(run=cmd_send)

    off = bridge_sub.add_parser("offer", help="выдать ожидающие сообщения для получателя")
    _add_db_and_json(off)
    off.add_argument("--to", required=True, help="ID получателя")
    off.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    off.add_argument("--context-only", action="store_true", help="вывести только отформатированный BRIDGE-CONTEXT")
    off.set_defaults(run=cmd_offer)

    ack = bridge_sub.add_parser("ack", help="подтвердить доставку offered-сообщения в контекст")
    _add_db_and_json(ack)
    ack.add_argument("--to", required=True, help="ID получателя")
    ack.add_argument("--id", required=True, help="ID сообщения")
    ack.add_argument("--evidence", help="дополнительная заметка о подтверждении")
    ack.set_defaults(run=cmd_ack)

    stp = bridge_sub.add_parser("stops", help="проверить активные sticky STOP-барьеры для получателя")
    _add_db_and_json(stp)
    stp.add_argument("--to", required=True, help="ID получателя")
    stp.set_defaults(run=cmd_stops)

    st = bridge_sub.add_parser("status", help="метаданные и квитанции сообщений участника")
    _add_db_and_json(st)
    st.add_argument("--actor", "--from", dest="actor", help="ID участника (или из ONEAM_SESSION_ID)")
    st.add_argument("--to", help="фильтр по получателю")
    st.add_argument("--id", help="фильтр по ID сообщения")
    st.set_defaults(run=cmd_status)

    cnc = bridge_sub.add_parser("cancel", help="явно отменить собственное сообщение или STOP")
    _add_db_and_json(cnc)
    cnc.add_argument("--actor", "--from", dest="actor", help="ID отправителя (или из ONEAM_SESSION_ID)")
    cnc.add_argument("--id", required=True, help="ID сообщения")
    cnc.add_argument("--reason", required=True, help="причина отмены")
    cnc.set_defaults(run=cmd_cancel)

    apull = bridge_sub.add_parser("ext-pull", help="импортировать handoff-задачи из опционального oneam-bridge в очередь")
    _add_db_and_json(apull)
    apull.add_argument("--to", required=True, help="ID получателя в локальной шине")
    apull.add_argument("--direction", help="фильтр направления (например external_to_local)")
    apull.add_argument("--status", default="pending")
    apull.add_argument("--limit", type=int, default=20)
    apull.set_defaults(run=cmd_ext_pull)

    apush = bridge_sub.add_parser("ext-push", help="отправить задачу в опциональный oneam-bridge")
    _add_db_and_json(apush)
    apush.add_argument("--direction", required=True, help="направление (например local_to_worker)")
    apush.add_argument("--title", required=True)
    apush.add_argument("--summary", required=True)
    apush.add_argument("--action")
    apush.add_argument("--done")
    apush.add_argument("--idempotency-key")
    apush.set_defaults(run=cmd_ext_push)
