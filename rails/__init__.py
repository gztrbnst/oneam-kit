"""Platform-agnostic safety rails for Git hooks and agent CLI checks."""

from .checks import (
    BINARY_EXTENSIONS,
    check_command_secrets,
    check_commit_message,
    check_diff_ai_mentions,
    check_diff_secrets,
    check_eol_bytes,
    check_staged_secret_paths,
    find_ai_mentions,
    fix_eol_file,
    is_secret_path,
    repair_eol_bytes,
)

__all__ = [
    "BINARY_EXTENSIONS",
    "check_command_secrets",
    "check_commit_message",
    "check_diff_ai_mentions",
    "check_diff_secrets",
    "check_eol_bytes",
    "check_staged_secret_paths",
    "find_ai_mentions",
    "fix_eol_file",
    "is_secret_path",
    "repair_eol_bytes",
]
