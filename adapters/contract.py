"""5-point harness adapter contract and profile-aware instruction generator."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys

VALID_PROFILES = ("safe-cloud", "local-full")


@dataclass(frozen=True)
class HarnessContract:
    name: str
    display_name: str
    default_profile: str
    bootstrap: str
    instructions_file: str
    skills_dir: str | None
    mcp_supported: bool
    pre_tool_hook: str
    telemetry: str
    cli_command: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


HARNESS_CONTRACTS: dict[str, HarnessContract] = {
    "antigravity": HarnessContract(
        name="antigravity",
        display_name="Antigravity (AGY)",
        default_profile="safe-cloud",
        bootstrap="SessionStart hook (adapters/antigravity/hooks/session_handoff.py)",
        instructions_file="~/.gemini/config/plugins/oneam/rules/AGENTS.md",
        skills_dir="~/.gemini/config/plugins/oneam/skills",
        mcp_supported=True,
        pre_tool_hook="PreInvocation/hooks.json + git hooks (oneam rails)",
        telemetry="~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl",
        cli_command="agy",
    ),
    "codex": HarnessContract(
        name="codex",
        display_name="OpenAI Codex",
        default_profile="safe-cloud",
        bootstrap="SessionStart hook (adapters/codex/hooks/session_handoff.py)",
        instructions_file="~/.codex/AGENTS.md",
        skills_dir="~/.codex/skills",
        mcp_supported=True,
        pre_tool_hook="Git hooks (oneam rails install) + optional PreToolUse (`oneam rails check --command`)",
        telemetry="~/.codex/sessions/*.jsonl",
        cli_command="codex",
    ),
    "opencode": HarnessContract(
        name="opencode",
        display_name="OpenCode",
        default_profile="safe-cloud",
        bootstrap="CLI bootstrap via `oneam context` / AGENTS.md",
        instructions_file="AGENTS.md (or ~/.config/opencode/AGENTS.md)",
        skills_dir="~/.config/opencode/skills",
        mcp_supported=True,
        pre_tool_hook="Git hooks (oneam rails install) + optional plugin pre-tool check",
        telemetry="~/.local/share/opencode/storage",
        cli_command="opencode",
    ),
    "hermes": HarnessContract(
        name="hermes",
        display_name="Hermes Agent",
        default_profile="safe-cloud",
        bootstrap="CLI bootstrap via `oneam context` in SOUL.md",
        instructions_file="~/.hermes/SOUL.md (or ~/.hermes/profiles/<name>/SOUL.md)",
        skills_dir="~/.hermes/skills",
        mcp_supported=True,
        pre_tool_hook="Git hooks (oneam rails install)",
        telemetry="~/.hermes/sessions",
        cli_command="hermes",
    ),
    "claude": HarnessContract(
        name="claude",
        display_name="Claude Code",
        default_profile="safe-cloud",
        bootstrap="SessionStart hook (adapters/claude-code/hooks/session_handoff.py)",
        instructions_file="~/.claude/CLAUDE.md",
        skills_dir="~/.claude/skills",
        mcp_supported=True,
        pre_tool_hook="Git hooks (oneam rails install) + optional PreToolUse (`oneam rails check --command`)",
        telemetry="~/.claude/projects",
        cli_command="claude",
    ),
    "deepseek": HarnessContract(
        name="deepseek",
        display_name="Local LLM Harness (DeepSeek / OpenAI-compatible)",
        default_profile="local-full",
        bootstrap="CLI bootstrap via `oneam context` + `oneam rig`",
        instructions_file="AGENTS.md (system prompt / workspace instructions)",
        skills_dir=None,
        mcp_supported=False,
        pre_tool_hook="Git hooks (oneam rails install) + `oneam rails check`",
        telemetry="session-bridge SQLite (~/.local/share/oneam/bridge/session-bridge.sqlite)",
        cli_command=None,
    ),
}


def get_contract(name: str) -> HarnessContract:
    key = (name or "").strip().lower()
    if key not in HARNESS_CONTRACTS:
        known = ", ".join(sorted(HARNESS_CONTRACTS))
        raise ValueError(f"неизвестный харнесс {name!r}; доступные: {known}")
    return HARNESS_CONTRACTS[key]


def render_instructions(
    harness_name: str,
    *,
    profile: str | None = None,
    include_rails: bool = True,
    include_bridge: bool = True,
) -> str:
    contract = get_contract(harness_name)
    resolved_profile = (profile or contract.default_profile).strip().lower()
    if resolved_profile not in VALID_PROFILES:
        raise ValueError(f"неизвестный профиль {resolved_profile!r}; допустимы: {', '.join(VALID_PROFILES)}")

    lines: list[str] = [
        f"# Инструкции OneAM · {contract.display_name} (`profile={resolved_profile}`)",
        "",
        "## 1. Контекст и память (Bootstrap)",
        "- В начале задачи прочитай `~/.config/oneam/config.json` (по умолчанию `root=~/OneAM`, `default_scope=personal`).",
        f"- Источник старта сессии: {contract.bootstrap}.",
        "- Если handoff не загружен автоматически, выполни `oneam context` и используй самый свежий handoff "
        "в пределах `handoff_max_age_days` и `handoff_max_bytes` (по умолчанию 7 дней и 8000 байт).",
        "- В Git-проекте с GitHub origin проверь открытые Issues (`gh issue list --state open --limit 10 --json number,title,labels`); "
        "в корне vault запросы к GitHub пропускай.",
        "- Открой `<root>/<scope>/index.md` и читай только относящиеся к задаче страницы. "
        "Используй `oneam-wiki`, `oneam-handoff`, `oneam-lint`.",
        "",
        f"## 2. Профиль безопасности (`{resolved_profile}`)",
    ]

    if resolved_profile == "safe-cloud":
        lines.extend([
            "- **Строгий режим `safe-cloud` (облачная модель):** никогда не передавай и не цитируй чувствительные данные "
            "(личные контакты, реквизиты, закрытые материалы), секреты, токены, `.env` и личные заметки из vault.",
            "- Для обработки чувствительных локальных данных (сырые логи, дампы, закрытые материалы) используй локальную LLM "
            "через `oneam rig ask`, а наружу передавай только короткие ссылки на задачи и агрегаты.",
            "- Внешние коммиты, PR и публичные заметки не должны содержать упоминаний ИИ/агентов и утечек секретов.",
        ])
    else:
        lines.extend([
            "- **Локальный профиль `local-full` (локальная LLM):** допускается анализ внутренних данных "
            "локально без отправки во внешние облачные API.",
            "- Запрещено выгружать чувствительные данные, секреты и приватные заметки в GitHub, внешние сервисы или публичные артефакты.",
            "- Все изменения в репозиториях проходят общие проверки секретов, EOL/BOM и запрета упоминаний ИИ.",
        ])

    if include_rails:
        lines.extend([
            "",
            "## 3. Нейтральные рельсы (`oneam rails`)",
            f"- Механизм контроля харнесса: {contract.pre_tool_hook}.",
            "- Перед коммитом/пушем проверяй staged-изменения через `oneam rails check --staged` (или установленные Git-хуки `oneam rails install`).",
        ])

    if include_bridge:
        lines.extend([
            "",
            "## 4. Межсессионная шина (`oneam bridge`)",
            "- Для координации с другими сессиями используй `oneam bridge list`, `oneam bridge send`, `oneam bridge offer`, `oneam bridge stops`.",
            "- Активный `STOP` в `oneam bridge stops --to <session>` блокирует новые записывающие действия до явной отмены (`cancel`) его отправителем.",
        ])

    lines.append("")
    return "\n".join(lines)


def cmd_list(args: argparse.Namespace) -> int:
    items = [contract.to_dict() for contract in HARNESS_CONTRACTS.values()]
    if args.json:
        print(json.dumps({"harnesses": items}, ensure_ascii=False))
    else:
        for contract in HARNESS_CONTRACTS.values():
            print(f"{contract.name:12s} profile={contract.default_profile:10s} skills={contract.skills_dir or '-'}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    try:
        contract = get_contract(args.harness)
    except ValueError as err:
        print(f"OneAM adapter: {err}", file=sys.stderr)
        return 1
    print(json.dumps(contract.to_dict(), ensure_ascii=False, indent=None if args.json else 2))
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    try:
        rendered = render_instructions(
            args.harness,
            profile=args.profile,
            include_rails=not args.no_rails,
            include_bridge=not args.no_bridge,
        )
    except ValueError as err:
        print(f"OneAM adapter: {err}", file=sys.stderr)
        return 1

    if args.out is not None:
        out_path = args.out.expanduser()
        if out_path.exists() and not args.force:
            print(f"OneAM adapter: файл уже существует ({out_path}); используйте --force для перезаписи", file=sys.stderr)
            return 1
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8", newline="\n")
        print(f"OneAM adapter: записано {out_path}")
    else:
        sys.stdout.write(rendered)
    return 0


def register_adapter_subparser(subparsers: argparse._SubParsersAction) -> None:
    adapter_parser = subparsers.add_parser("adapter", help="контракт адаптеров харнессов и генератор инструкций")
    adapter_sub = adapter_parser.add_subparsers(dest="adapter_command", required=True)

    lst = adapter_sub.add_parser("list", help="список поддерживаемых харнессов и их контрактов")
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(run=cmd_list)

    shw = adapter_sub.add_parser("show", help="показать 5-точечный контракт выбранного харнесса")
    shw.add_argument("harness", choices=tuple(HARNESS_CONTRACTS.keys()))
    shw.add_argument("--json", action="store_true")
    shw.set_defaults(run=cmd_show)

    rnd = adapter_sub.add_parser("render", help="сгенерировать инструкции для харнесса из канонического источника")
    rnd.add_argument("harness", choices=tuple(HARNESS_CONTRACTS.keys()))
    rnd.add_argument("--profile", choices=VALID_PROFILES, help="профиль безопасности (по умолчанию из контракта харнесса)")
    rnd.add_argument("--out", type=Path, help="сохранить результат в файл")
    rnd.add_argument("--force", action="store_true", help="разрешить перезапись существующего файла --out")
    rnd.add_argument("--no-rails", action="store_true", help="не включать секцию oneam rails")
    rnd.add_argument("--no-bridge", action="store_true", help="не включать секцию oneam bridge")
    rnd.set_defaults(run=cmd_render)
