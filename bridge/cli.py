"""CLI subcommands for `oneam bridge` (session-bridge 2.0)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from .client import BridgeClient, open_bridge
from .ext_adapter import pull_from_oneam_bridge, push_to_oneam_bridge
from .http_transport import (
    BridgeRemoteConfig,
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    RemoteSessionBridge,
    load_remote_config,
    serve_bridge,
    strip_url_credentials,
)
from .store import (
    DEFAULT_BUDGET,
    DEFAULT_OFFER_LIMIT,
    DEFAULT_SESSION_TTL_SEC,
    MAX_MESSAGE_LENGTH,
    VALID_HARNESSES,
    VALID_KINDS,
    BridgeError,
    default_db_path,
    format_delivery_context,
)


def _open_bridge(args: argparse.Namespace) -> BridgeClient:
    return open_bridge(db=args.db, url=args.url, token=args.token)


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


def _read_message(args: argparse.Namespace) -> str:
    if args.message is not None:
        text = args.message
    else:
        # Binary reads preserve CRLF and trailing newlines. Allow a UTF-8 BOM.
        limit = MAX_MESSAGE_LENGTH * 4 + 3
        if args.stdin or args.message_file == "-":
            if sys.stdin is None:
                raise BridgeError("stdin недоступен")
            data = sys.stdin.buffer.read(limit + 1)
        else:
            with Path(args.message_file).open("rb") as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            raise BridgeError(f"сообщение превышает {MAX_MESSAGE_LENGTH} символов")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise BridgeError("для сообщения требуется UTF-8") from None
    if not text.strip() or len(text) > MAX_MESSAGE_LENGTH:
        raise BridgeError(f"текст сообщения должен содержать от 1 до {MAX_MESSAGE_LENGTH} символов")
    if args.message_sha256 is not None:
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != args.message_sha256.lower():
            raise BridgeError("SHA-256 сообщения не совпадает, отправка отменена")
    return text


def cmd_send(args: argparse.Namespace) -> int:
    try:
        sender = _resolve_actor(args.sender)
        message = _read_message(args)
        bridge = _open_bridge(args)
        record = bridge.enqueue(
            sender=sender,
            recipient=args.to,
            message=message,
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
        messages = bridge.offer(
            args.to,
            budget=args.budget,
            sender=args.sender,
            limit=args.limit,
        )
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
        env_actor = os.environ.get("ONEAM_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
        if args.actor or env_actor:
            actor: str | None = _resolve_actor(args.actor)
        elif args.to:
            actor = None
        else:
            raise BridgeError("укажите --from/--actor, --to или задайте ONEAM_SESSION_ID")
        rows = bridge.status(actor, recipient=args.to, message_id=args.id)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit({"messages": rows}, as_json=args.json)


def cmd_cancel(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        if args.sender:
            reason = args.reason or "bulk cancel"
            record = bridge.cancel_bulk(sender=args.sender, recipient=args.to, reason=reason)
        else:
            if not args.id:
                raise BridgeError("укажите --id <message_id> или --sender <sender>")
            if not args.reason:
                raise BridgeError("для отмены сообщения по --id требуется --reason")
            actor = _resolve_actor(args.actor)
            record = bridge.cancel(actor, args.id, args.reason)
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)
    return _emit(record, as_json=args.json)


def cmd_monitor(args: argparse.Namespace) -> int:
    # Never inherit the shared Bridge token or open a local store.
    url = os.environ.get("ONEAM_MONITOR_URL", "").strip()
    token = os.environ.get("ONEAM_MONITOR_TOKEN", "").strip()
    try:
        if not url or not token:
            raise BridgeError("ERROR: configure ONEAM_MONITOR_URL and ONEAM_MONITOR_TOKEN")
        client = RemoteSessionBridge(BridgeRemoteConfig(url=url, token=token, timeout_sec=3))
        return _emit(client.monitor(), as_json=args.json)
    except BridgeError as exc:
        return _fail(exc, as_json=args.json)


def cmd_health(args: argparse.Namespace) -> int:
    try:
        bridge = _open_bridge(args)
        if isinstance(bridge, RemoteSessionBridge):
            remote_status = bridge.health()
            return _emit(
                {
                    "ok": bool(remote_status.get("ok", True)),
                    "mode": "http",
                    "url": strip_url_credentials(bridge.base_url),
                    "token_configured": bool(bridge.token),
                    "remote": remote_status,
                },
                as_json=args.json,
            )
        db = args.db if getattr(args, "db", None) is not None else default_db_path()
        bridge.list_sessions(include_stale=False)
        return _emit(
            {
                "ok": True,
                "mode": "sqlite",
                "db": str(db),
            },
            as_json=args.json,
        )
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        cfg = load_remote_config(token=args.token)
        server = serve_bridge(
            host=args.host,
            port=args.port,
            db_path=args.db,
            token=None if args.clients_file else cfg.token,
            clients_file=args.clients_file,
        )
    except (BridgeError, OSError) as err:
        return _fail(err, as_json=args.json)

    bound_host, bound_port = server.server_address[:2]
    info = {
        "ok": True,
        "service": "oneam-bridge",
        "listening": f"http://{bound_host}:{bound_port}",
        "auth_required": bool(args.clients_file or cfg.token),
        "db": str(args.db or default_db_path()),
    }
    print(json.dumps(info, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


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
    parser.add_argument("--db", type=Path, help="путь к локальному SQLite-файлу session-bridge")
    parser.add_argument("--url", help="URL удалённого HTTP bridge (или ONEAM_BRIDGE_URL)")
    parser.add_argument("--token", help="Bearer-токен удалённого HTTP bridge (или ONEAM_BRIDGE_TOKEN)")
    parser.add_argument("--json", action="store_true", help="компактный JSON-вывод")


def register_bridge_subparser(subparsers: argparse._SubParsersAction) -> None:
    bridge_parser = subparsers.add_parser(
        "bridge",
        help="межсессионная шина session-bridge 2.0 (SQLite + HTTP-мост + опциональный oneam-bridge)",
    )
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
    source = snd.add_mutually_exclusive_group(required=True)
    source.add_argument("--message", help="текст сообщения (через .cmd только одна строка)")
    source.add_argument("--message-file", metavar="PATH", help="файл UTF-8 или - для stdin")
    source.add_argument("--stdin", action="store_true", help="прочитать сообщение из stdin (UTF-8)")
    snd.add_argument("--message-sha256", metavar="HEX", help="проверить SHA-256 текста UTF-8 без BOM до отправки")
    snd.add_argument("--summary", default="", help="краткая тема (до 180 симв.)")
    snd.add_argument("--kind", choices=VALID_KINDS, default="task")
    snd.add_argument("--topic", help="явный ключ темы для ревизий (по умолчанию --revision 1)")
    snd.add_argument("--revision", type=int, help="положительный номер ревизии (при --topic по умолчанию 1)")
    snd.add_argument("--supersedes", help="ID собственной более ранней ревизии")
    snd.add_argument("--expires-at", help="ISO-8601 с timezone (только для task/status)")
    snd.add_argument("--idempotency-key", help="ключ идемпотентности")
    snd.set_defaults(run=cmd_send)

    off = bridge_sub.add_parser("offer", help="выдать ожидающие сообщения для получателя")
    _add_db_and_json(off)
    off.add_argument("--to", required=True, help="ID получателя")
    off.add_argument("--from", dest="sender", help="фильтр по ID отправителя")
    off.add_argument("--limit", type=int, default=DEFAULT_OFFER_LIMIT, help=f"максимум сообщений (по умолчанию {DEFAULT_OFFER_LIMIT})")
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

    cnc = bridge_sub.add_parser("cancel", help="явно отменить собственное сообщение, STOP или массово очистить очередь по --sender")
    _add_db_and_json(cnc)
    cnc.add_argument("--actor", "--from", dest="actor", help="ID отправителя (или из ONEAM_SESSION_ID)")
    cnc_target = cnc.add_mutually_exclusive_group(required=True)
    cnc_target.add_argument("--id", help="ID одиночного сообщения")
    cnc_target.add_argument("--sender", help="массово отменить активные сообщения указанного отправителя")
    cnc.add_argument("--to", help="фильтр получателя (для массовой отмены по --sender)")
    cnc.add_argument("--reason", help="причина отмены (обязательна для --id; для --sender по умолчанию 'bulk cancel')")
    cnc.set_defaults(run=cmd_cancel)

    monitor = bridge_sub.add_parser("monitor", help="сводка очереди через HTTP с отдельным правом monitor")
    monitor.add_argument("--json", action="store_true")
    monitor.set_defaults(run=cmd_monitor)

    hlth = bridge_sub.add_parser("health", help="проверить доступность локального или удалённого HTTP bridge")
    _add_db_and_json(hlth)
    hlth.set_defaults(run=cmd_health)

    srv = bridge_sub.add_parser("serve", help="запустить HTTP-сервер session-bridge 2.0 для межмашинного моста")
    srv.add_argument("--host", default=DEFAULT_HTTP_HOST, help=f"адрес прослушивания (по умолчанию {DEFAULT_HTTP_HOST})")
    srv.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT, help=f"порт (по умолчанию {DEFAULT_HTTP_PORT})")
    srv.add_argument("--db", type=Path, help="путь к SQLite-файлу session-bridge")
    auth = srv.add_mutually_exclusive_group()
    auth.add_argument("--clients-file", type=Path, help="JSON с правами клиентов вместо общего токена")
    auth.add_argument("--token", help="Bearer-токен авторизации (или ONEAM_BRIDGE_TOKEN; обязателен вне loopback)")
    srv.add_argument("--json", action="store_true", help="компактный JSON-вывод")
    srv.set_defaults(run=cmd_serve)

    apull = bridge_sub.add_parser(
        "ext-pull",
        help="импортировать handoff-задачи из опционального oneam-bridge в очередь",
    )
    _add_db_and_json(apull)
    apull.add_argument("--to", required=True, help="ID получателя в локальной шине")
    apull.add_argument("--direction", help="фильтр направления (например external_to_local)")
    apull.add_argument("--status", default="pending")
    apull.add_argument("--limit", type=int, default=20)
    apull.set_defaults(run=cmd_ext_pull)

    apush = bridge_sub.add_parser(
        "ext-push",
        help="отправить задачу в опциональный oneam-bridge",
    )
    _add_db_and_json(apush)
    apush.add_argument("--direction", required=True, help="направление (например local_to_worker)")
    apush.add_argument("--title", required=True)
    apush.add_argument("--summary", required=True)
    apush.add_argument("--action")
    apush.add_argument("--done")
    apush.add_argument("--idempotency-key")
    apush.set_defaults(run=cmd_ext_push)
