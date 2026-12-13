"""CLI registration for `oneam sync`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .gdrive import sync_to_gdrive


def cmd_sync_gdrive(args: argparse.Namespace) -> int:
    try:
        report = sync_to_gdrive(
            remote=args.remote,
            vault_root=args.vault,
            staging_dir=args.staging_dir,
            wiki_paths=args.wiki,
            include_all_wiki=bool(args.include_all_wiki),
            dry_run=bool(args.dry_run),
            rclone_bin=args.rclone_bin,
        )
    except (ValueError, RuntimeError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"OneAM sync gdrive: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "OK" if report["ok"] else f"FAIL (rc={report['returncode']})"
        print(
            f"OneAM sync gdrive [{report['mode']}]: {status} · "
            f"remote={report['remote']} · файлов={report['files_total']} · "
            f"маскировано={report['redacted_count']}"
        )
        if report.get("stderr") and not report["ok"]:
            print(report["stderr"], file=sys.stderr)
    return 0 if report["ok"] else 1


def register_sync_subparser(subparsers: argparse._SubParsersAction) -> None:
    sync_parser = subparsers.add_parser(
        "sync",
        help="синхронизация очищенного read-only зеркала personal/ во внешние хранилища",
    )
    sync_sub = sync_parser.add_subparsers(dest="sync_command", required=True)

    gdrive_parser = sync_sub.add_parser(
        "gdrive",
        help="синхронизировать personal/ (handoffs + index + wiki) в Google Drive через rclone с маскировкой PII",
    )
    gdrive_parser.add_argument(
        "--remote",
        default=None,
        help="назначение rclone (например, gdrive:OneAM-Mirror; или ONEAM_GDRIVE_REMOTE)",
    )
    gdrive_parser.add_argument("--vault", type=Path, default=None, help="переопределить путь к vault OneAM")
    gdrive_parser.add_argument(
        "--staging-dir",
        type=Path,
        default=None,
        help="сохранить очищенный staging-каталог по указанному пути вместо временного",
    )
    gdrive_parser.add_argument(
        "--wiki",
        action="append",
        default=None,
        metavar="REL_PATH",
        help="добавить файл или подкаталог из personal/wiki/ (можно повторять)",
    )
    gdrive_parser.add_argument(
        "--include-all-wiki",
        action="store_true",
        help="включить все markdown-страницы из personal/wiki/",
    )
    gdrive_parser.add_argument("--dry-run", action="store_true", help="прогон rclone с --dry-run")
    gdrive_parser.add_argument("--rclone-bin", default="rclone", help="путь к бинарнику rclone")
    gdrive_parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    gdrive_parser.set_defaults(run=cmd_sync_gdrive)
