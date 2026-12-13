"""CLI registration for `oneam mcp`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .http_server import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    check_remote_mcp_health,
    load_mcp_config,
    serve_mcp,
)
from .tools import MCP_TOOLS, McpVaultContext


def cmd_mcp_tools(args: argparse.Namespace) -> int:
    if args.json:
        print(json.dumps({"tools": MCP_TOOLS}, ensure_ascii=False, indent=2))
    else:
        for tool in MCP_TOOLS:
            print(f"{tool['name']:30s} {tool['description']}")
    return 0


def cmd_mcp_serve(args: argparse.Namespace) -> int:
    cfg = load_mcp_config(
        host=args.host,
        port=args.port,
        token=args.token,
    )
    ctx = McpVaultContext.from_environment(
        vault_root=args.vault,
        inbox_dir=args.inbox,
        bridge_db=args.bridge_db,
    )
    try:
        print(
            f"OneAM MCP server listening on http://{cfg.host}:{cfg.port}/mcp "
            f"(scope=personal, tools={len(MCP_TOOLS)}, auth={'bearer' if cfg.token else 'none'})",
            file=sys.stderr,
        )
        serve_mcp(
            ctx,
            host=cfg.host,
            port=cfg.port,
            token=cfg.token,
            public_url=args.public_url or cfg.public_url,
        )
    except ValueError as exc:
        print(f"OneAM mcp serve: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"OneAM mcp serve: ошибка запуска сервера: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_mcp_health(args: argparse.Namespace) -> int:
    cfg = load_mcp_config(url=args.url, token=args.token, timeout_sec=args.timeout)
    target_url = cfg.url or f"http://{cfg.host}:{cfg.port}"
    result = check_remote_mcp_health(target_url, token=cfg.token, timeout_sec=cfg.timeout_sec)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result.get("ok"):
            health = result.get("health") or {}
            print(
                f"OK {health.get('service', 'oneam-mcp')} "
                f"(url={result['url']}, protocol={health.get('protocol')}, tools={health.get('tools')})"
            )
        else:
            print(f"FAIL {result['url']}: {result.get('error')}", file=sys.stderr)
    return 0 if result.get("ok") else 1


def register_mcp_subparser(subparsers: argparse._SubParsersAction) -> None:
    mcp_parser = subparsers.add_parser(
        "mcp",
        help="Remote MCP-сервер (Streamable HTTP) для веб-чатов Gemini/ChatGPT",
    )
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command", required=True)

    serve_parser = mcp_sub.add_parser("serve", help="запустить Streamable HTTP MCP-сервер")
    serve_parser.add_argument("--host", default=None, help=f"адрес привязки (по умолчанию {DEFAULT_MCP_HOST})")
    serve_parser.add_argument("--port", type=int, default=None, help=f"порт (по умолчанию {DEFAULT_MCP_PORT})")
    serve_parser.add_argument("--token", default=None, help="Bearer-токен (или ONEAM_MCP_TOKEN / ~/.config/oneam/mcp.env)")
    serve_parser.add_argument("--public-url", default=None, help="внешний HTTPS URL для OAuth metadata (или ONEAM_MCP_PUBLIC_URL)")
    serve_parser.add_argument("--vault", type=Path, default=None, help="переопределить путь к vault OneAM")
    serve_parser.add_argument("--inbox", type=Path, default=None, help="переопределить каталог push-inbox")
    serve_parser.add_argument("--bridge-db", type=Path, default=None, help="переопределить путь к session-bridge.sqlite")
    serve_parser.set_defaults(run=cmd_mcp_serve)

    tools_parser = mcp_sub.add_parser("tools", help="показать список инструментов MCP")
    tools_parser.add_argument("--json", action="store_true")
    tools_parser.set_defaults(run=cmd_mcp_tools)

    health_parser = mcp_sub.add_parser("health", help="проверить доступность MCP-сервера")
    health_parser.add_argument("--url", default=None, help="URL MCP-сервера (или ONEAM_MCP_URL)")
    health_parser.add_argument("--token", default=None, help="Bearer-токен (или ONEAM_MCP_TOKEN)")
    health_parser.add_argument("--timeout", type=float, default=None, help="таймаут в секундах")
    health_parser.add_argument("--json", action="store_true")
    health_parser.set_defaults(run=cmd_mcp_health)
