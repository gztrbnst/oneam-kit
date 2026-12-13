"""Configuration loader and secret-safe error helpers for oneam kanban."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

DEFAULT_PROVIDER = "vikunja"
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_NEEDS_HUMAN_LABEL = "needs-human"
DEFAULT_WEBHOOK_FILTER_MODE = "targeted"
DEFAULT_WEBHOOK_TTL_SEC = 86400
VALID_WEBHOOK_FILTER_MODES = ("targeted", "strict", "all")

_PROVIDER_KEYS = ("ONEAM_KANBAN_PROVIDER",)
_URL_KEYS = ("ONEAM_KANBAN_URL", "VIKUNJA_URL")
_TOKEN_KEYS = ("ONEAM_KANBAN_TOKEN", "VIKUNJA_TOKEN", "VIKUNJA_API_TOKEN")
_PROJECT_KEYS = ("ONEAM_KANBAN_PROJECT", "VIKUNJA_PROJECT")
_LABEL_KEYS = ("ONEAM_KANBAN_NEEDS_HUMAN_LABEL",)
_WEBHOOK_SECRET_KEYS = ("ONEAM_KANBAN_WEBHOOK_SECRET", "VIKUNJA_WEBHOOK_SECRET")
_WEBHOOK_FILTER_KEYS = ("ONEAM_KANBAN_WEBHOOK_FILTER",)
_WEBHOOK_TTL_KEYS = ("ONEAM_KANBAN_WEBHOOK_TTL_SEC",)
_TIMEOUT_KEYS = ("ONEAM_KANBAN_TIMEOUT",)

_SECRET_SANITIZE_RE = re.compile(
    r"(?i)(?:authorization\s*[:=]\s*(?:bearer\s+)?[^\s,;\"']+|"
    r"bearer\s+[A-Za-z0-9._\-+/=]+|"
    r"(?:api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;\"']+)"
)


def sanitize_detail(text: str, *, limit: int = 500) -> str:
    cleaned = _SECRET_SANITIZE_RE.sub("[REDACTED]", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def strip_url_credentials(url: str) -> str:
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    netloc = parts.hostname or ""
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


class KanbanError(RuntimeError):
    """Structured, secret-safe error raised by kanban operations."""

    def __init__(
        self,
        category: str,
        detail: str,
        *,
        http_status: int | None = None,
        findings: list[dict[str, Any]] | None = None,
    ) -> None:
        self.category = category
        self.detail = sanitize_detail(detail)
        self.http_status = http_status
        self.findings = list(findings) if findings else []
        super().__init__(self.format_message())

    def format_message(self) -> str:
        parts = [f"[{self.category}]"]
        if self.http_status is not None:
            parts.append(f"HTTP {self.http_status}")
        parts.append(self.detail)
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": {
                "category": self.category,
                "http_status": self.http_status,
                "detail": self.detail,
            },
        }
        if self.findings:
            payload["error"]["findings"] = self.findings
        return payload


@dataclass(frozen=True)
class KanbanConfig:
    provider: str = DEFAULT_PROVIDER
    base_url: str = ""
    token: str | None = None
    default_project: str | None = None
    needs_human_label: str = DEFAULT_NEEDS_HUMAN_LABEL
    webhook_secret: str | None = None
    webhook_filter_mode: str = DEFAULT_WEBHOOK_FILTER_MODE
    webhook_ttl_sec: int = DEFAULT_WEBHOOK_TTL_SEC
    timeout_sec: float = DEFAULT_TIMEOUT_SEC

    def safe_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "base_url": strip_url_credentials(self.base_url),
            "token_configured": bool(self.token),
            "default_project": self.default_project,
            "needs_human_label": self.needs_human_label,
            "webhook_secret_configured": bool(self.webhook_secret),
            "webhook_filter_mode": self.webhook_filter_mode,
            "webhook_ttl_sec": self.webhook_ttl_sec,
            "timeout_sec": self.timeout_sec,
        }


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _first_nonempty(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _load_json_section(home: Path) -> dict[str, Any]:
    path = home / ".config/oneam/config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    section = data.get("kanban") if isinstance(data, dict) else None
    return section if isinstance(section, dict) else {}


def _parse_timeout(raw: Any, default: float = DEFAULT_TIMEOUT_SEC) -> float:
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise KanbanError("config", f"некорректный timeout: {raw!r}") from exc
    if value <= 0:
        raise KanbanError("config", "timeout должен быть положительным числом")
    return value


def _parse_nonneg_int(raw: Any, default: int, field: str) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise KanbanError("config", f"некорректный {field}: {raw!r}") from exc
    if value < 0:
        raise KanbanError("config", f"{field} должен быть >= 0")
    return value


def load_config(
    *,
    provider: str | None = None,
    base_url: str | None = None,
    token: str | None = None,
    default_project: str | None = None,
    needs_human_label: str | None = None,
    webhook_secret: str | None = None,
    webhook_filter_mode: str | None = None,
    webhook_ttl_sec: int | None = None,
    timeout_sec: float | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    env_file: Path | None = None,
) -> KanbanConfig:
    """Resolve kanban config: CLI > env > kanban.env > ~/.config/oneam/config.json."""
    active_env = os.environ if env is None else env
    active_home = Path.home() if home is None else home

    env_path = env_file
    if env_path is None:
        raw_env_file = active_env.get("ONEAM_KANBAN_ENV_FILE")
        env_path = Path(raw_env_file).expanduser() if raw_env_file else (active_home / ".config/oneam/kanban.env")

    file_values = parse_env_file(env_path)
    json_values = _load_json_section(active_home)

    resolved_provider = (
        provider
        or _first_nonempty(active_env, _PROVIDER_KEYS)
        or _first_nonempty(file_values, _PROVIDER_KEYS)
        or (str(json_values["provider"]).strip() if isinstance(json_values.get("provider"), str) else None)
        or DEFAULT_PROVIDER
    ).lower()

    resolved_url = (
        base_url
        or _first_nonempty(active_env, _URL_KEYS)
        or _first_nonempty(file_values, _URL_KEYS)
        or (str(json_values["url"]).strip() if isinstance(json_values.get("url"), str) else None)
        or (str(json_values["base_url"]).strip() if isinstance(json_values.get("base_url"), str) else None)
        or ""
    ).rstrip("/")

    resolved_token = (
        token
        or _first_nonempty(active_env, _TOKEN_KEYS)
        or _first_nonempty(file_values, _TOKEN_KEYS)
        or (str(json_values["token"]).strip() if isinstance(json_values.get("token"), str) else None)
    )

    resolved_project = (
        default_project
        or _first_nonempty(active_env, _PROJECT_KEYS)
        or _first_nonempty(file_values, _PROJECT_KEYS)
        or (str(json_values["default_project"]).strip() if isinstance(json_values.get("default_project"), str) else None)
    )

    resolved_label = (
        needs_human_label
        or _first_nonempty(active_env, _LABEL_KEYS)
        or _first_nonempty(file_values, _LABEL_KEYS)
        or (
            str(json_values["needs_human_label"]).strip()
            if isinstance(json_values.get("needs_human_label"), str)
            else None
        )
        or DEFAULT_NEEDS_HUMAN_LABEL
    )

    resolved_secret = (
        webhook_secret
        or _first_nonempty(active_env, _WEBHOOK_SECRET_KEYS)
        or _first_nonempty(file_values, _WEBHOOK_SECRET_KEYS)
        or (str(json_values["webhook_secret"]).strip() if isinstance(json_values.get("webhook_secret"), str) else None)
    )

    resolved_filter_mode = (
        webhook_filter_mode
        or _first_nonempty(active_env, _WEBHOOK_FILTER_KEYS)
        or _first_nonempty(file_values, _WEBHOOK_FILTER_KEYS)
        or (
            str(json_values["webhook_filter_mode"]).strip()
            if isinstance(json_values.get("webhook_filter_mode"), str)
            else None
        )
        or DEFAULT_WEBHOOK_FILTER_MODE
    ).lower()
    if resolved_filter_mode not in VALID_WEBHOOK_FILTER_MODES:
        raise KanbanError(
            "config",
            f"некорректный webhook_filter_mode={resolved_filter_mode!r}; допустимы {VALID_WEBHOOK_FILTER_MODES}",
        )

    raw_webhook_ttl: Any = webhook_ttl_sec
    if raw_webhook_ttl is None:
        raw_webhook_ttl = (
            _first_nonempty(active_env, _WEBHOOK_TTL_KEYS)
            or _first_nonempty(file_values, _WEBHOOK_TTL_KEYS)
            or json_values.get("webhook_ttl_sec")
        )
    resolved_webhook_ttl = _parse_nonneg_int(raw_webhook_ttl, DEFAULT_WEBHOOK_TTL_SEC, "webhook_ttl_sec")

    raw_timeout: Any = timeout_sec
    if raw_timeout is None:
        raw_timeout = (
            _first_nonempty(active_env, _TIMEOUT_KEYS)
            or _first_nonempty(file_values, _TIMEOUT_KEYS)
            or json_values.get("timeout_sec")
        )
    resolved_timeout = _parse_timeout(raw_timeout, DEFAULT_TIMEOUT_SEC)

    return KanbanConfig(
        provider=resolved_provider,
        base_url=resolved_url,
        token=resolved_token,
        default_project=resolved_project,
        needs_human_label=resolved_label,
        webhook_secret=resolved_secret,
        webhook_filter_mode=resolved_filter_mode,
        webhook_ttl_sec=resolved_webhook_ttl,
        timeout_sec=resolved_timeout,
    )
