"""CLI subcommands for `oneam rig`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .client import (
    TASK_PROFILES,
    VALID_LANES,
    VALID_REASONING_EFFORTS,
    RigError,
    ask_rig,
    atomic_write_text,
    check_health,
    load_rig_config,
)


def _add_common_rig_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", help="URL OpenAI-совместимого локального LLM-эндпоинта (по умолчанию из env/config)")
    parser.add_argument("--api-key", help="Bearer API key (предпочтительно передавать через env или --env-file)")
    parser.add_argument("--env-file", type=Path, help="путь к env-файлу с настройками LLM (формат KEY=VALUE)")
    parser.add_argument("--model", help="имя локальной модели (по умолчанию local)")
    parser.add_argument("--lane", choices=VALID_LANES, help="дорожка запроса (interactive или background)")
    parser.add_argument("--timeout", type=float, help="таймаут HTTP-запроса в секундах")
    parser.add_argument("--json", action="store_true", help="вывести структурированный JSON-результат")


def _load_prompt_text(args: argparse.Namespace) -> str:
    parts: list[str] = []
    if args.prompt is not None:
        parts.append(args.prompt)
    elif args.prompt_file is not None:
        try:
            parts.append(args.prompt_file.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise RigError("config_error", f"не удалось прочитать prompt-file {args.prompt_file}: {exc}") from exc
    elif not sys.stdin.isatty():
        parts.append(sys.stdin.read())
    else:
        raise RigError("config_error", "укажите --prompt, --prompt-file или передайте текст через stdin")

    if args.input_file is not None:
        try:
            input_text = args.input_file.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise RigError("config_error", f"не удалось прочитать input-file {args.input_file}: {exc}") from exc
        parts.append(input_text)

    return "\n\n".join(part for part in parts if part)


def cmd_health(args: argparse.Namespace) -> int:
    try:
        config = load_rig_config(
            env_file=args.env_file,
            base_url=args.base_url,
            api_key=args.api_key,
            model=args.model,
            lane=args.lane,
            timeout_sec=args.timeout,
        )
        result = check_health(config)
    except RigError as err:
        if args.json:
            print(json.dumps(err.to_dict(), ensure_ascii=False))
        else:
            print(f"OneAM rig: {err}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        models = ", ".join(result["models"]) if result["models"] else "(нет данных)"
        print(f"OK {result['endpoint']} ({result['elapsed_ms']} ms) models: {models}")
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    try:
        prompt_text = _load_prompt_text(args)
        system_prompt = args.system
        if args.system_file is not None:
            try:
                system_prompt = args.system_file.read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise RigError("config_error", f"не удалось прочитать system-file {args.system_file}: {exc}") from exc

        config = load_rig_config(
            env_file=args.env_file,
            base_url=args.base_url,
            api_key=args.api_key,
            model=args.model,
            lane=args.lane,
            profile=args.profile,
            reasoning_effort=args.reasoning_effort,
            max_tokens=args.max_tokens,
            temperature=args.temperature,
            timeout_sec=args.timeout,
        )
        response = ask_rig(
            prompt_text,
            config,
            system_prompt=system_prompt,
            retry_on_length_max_tokens=args.retry_on_length,
            fail_on_length=args.fail_on_length,
        )
        if args.out_file is not None:
            atomic_write_text(args.out_file, response.content)
    except RigError as err:
        if args.json:
            print(json.dumps(err.to_dict(), ensure_ascii=False))
        else:
            print(f"OneAM rig: {err}", file=sys.stderr)
        return 1

    if args.json:
        payload = response.to_dict(include_content=args.out_file is None)
        if args.out_file is not None:
            payload["out_file"] = str(args.out_file)
        print(json.dumps(payload, ensure_ascii=False))
    elif args.out_file is None:
        sys.stdout.write(response.content)
        if not response.content.endswith("\n"):
            sys.stdout.write("\n")
    return 0


def register_rig_subparser(subparsers: argparse._SubParsersAction) -> None:
    rig_parser = subparsers.add_parser("rig", help="единый клиент локальных OpenAI-совместимых LLM")
    rig_sub = rig_parser.add_subparsers(dest="rig_command", required=True)

    health_parser = rig_sub.add_parser("health", help="проверить доступность локального LLM-эндпоинта (/models)")
    _add_common_rig_args(health_parser)
    health_parser.set_defaults(run=cmd_health)

    ask_parser = rig_sub.add_parser("ask", help="отправить запрос локальной модели")
    _add_common_rig_args(ask_parser)
    prompt_group = ask_parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", help="текст промпта")
    prompt_group.add_argument("--prompt-file", type=Path, help="файл с текстом промпта")
    ask_parser.add_argument("--input-file", type=Path, help="дополнительный входной файл (добавляется после промпта)")
    sys_group = ask_parser.add_mutually_exclusive_group()
    sys_group.add_argument("--system", help="system prompt")
    sys_group.add_argument("--system-file", type=Path, help="файл с system prompt")
    ask_parser.add_argument("--out-file", type=Path, help="сохранить ответ в файл (UTF-8 без BOM)")
    ask_parser.add_argument(
        "--profile", choices=tuple(TASK_PROFILES),
        help="профиль задачи (по умолчанию summary для background, иначе interactive)",
    )
    ask_parser.add_argument("--reasoning-effort", choices=VALID_REASONING_EFFORTS, help="глубина рассуждений")
    ask_parser.add_argument("--max-tokens", type=int, help="максимум выходных токенов вместо значения профиля")
    ask_parser.add_argument("--temperature", type=float, help="температура генерации")
    ask_parser.add_argument(
        "--retry-on-length",
        type=int,
        metavar="MAX_TOKENS",
        help="при любом ответе с finish_reason=length повторить с увеличенным max_tokens",
    )
    ask_parser.add_argument(
        "--fail-on-length",
        action="store_true", default=True,
        help="по умолчанию возвращать ошибку, если finish_reason=length (даже при непустом тексте)",
    )
    ask_parser.set_defaults(run=cmd_ask)
