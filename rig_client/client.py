"""Core HTTP client and configuration loader for local rig LLM servers."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "local"
DEFAULT_MAX_TOKENS = 16384
TASK_PROFILES = {
    "summary": ("low", 8192),
    "extract": ("none", 4096),
    "interactive": ("low", DEFAULT_MAX_TOKENS),
    "review": ("high", 32768),
}
DEFAULT_TIMEOUT_SEC = 180.0
VALID_LANES = ("interactive", "background")
VALID_REASONING_EFFORTS = ("none", "low", "medium", "high")

_URL_KEYS = ("ONEAM_RIG_URL", "RIG_LLM_URL", "LOCAL_LLM_URL", "LLM_BASE_URL")
_API_KEY_KEYS = ("ONEAM_RIG_API_KEY", "RIG_LLM_API_KEY", "LOCAL_LLM_API_KEY", "LLM_API_KEY")
_MODEL_KEYS = ("ONEAM_RIG_MODEL", "RIG_LLM_MODEL", "LOCAL_LLM_MODEL", "LLM_MODEL")
_TIMEOUT_KEYS = ("ONEAM_RIG_TIMEOUT", "RIG_LLM_TIMEOUT")

_SECRET_SANITIZE_RE = re.compile(
    r"(?i)(?:authorization\s*[:=]\s*(?:bearer\s+)?[^\s,;\"']+|bearer\s+[A-Za-z0-9._\-+/=]+|(?:api[_-]?key|token)\s*[:=]\s*[^\s,;\"']+)"
)


class RigError(RuntimeError):
    """Structured, secret-safe error raised by rig_client operations."""

    def __init__(
        self,
        category: str,
        detail: str,
        *,
        http_status: int | None = None,
        finish_reason: str | None = None,
        elapsed_ms: int | None = None,
    ) -> None:
        self.category = category
        self.detail = sanitize_detail(detail)
        self.http_status = http_status
        self.finish_reason = finish_reason
        self.elapsed_ms = elapsed_ms
        super().__init__(self.format_message())

    def format_message(self) -> str:
        parts = [f"[{self.category}]"]
        if self.http_status is not None:
            parts.append(f"HTTP {self.http_status}")
        if self.finish_reason:
            parts.append(f"finish_reason={self.finish_reason}")
        parts.append(self.detail)
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "category": self.category,
                "http_status": self.http_status,
                "finish_reason": self.finish_reason,
                "detail": self.detail,
                "elapsed_ms": self.elapsed_ms,
            },
        }


@dataclass(frozen=True)
class RigConfig:
    base_url: str = DEFAULT_BASE_URL
    api_key: str | None = None
    model: str = DEFAULT_MODEL
    lane: str = "interactive"
    reasoning_effort: str | None = "low"
    max_tokens: int = DEFAULT_MAX_TOKENS
    temperature: float | None = None
    timeout_sec: float = DEFAULT_TIMEOUT_SEC


@dataclass(frozen=True)
class RigResponse:
    content: str
    reasoning_content: str = ""
    finish_reason: str | None = None
    model: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    elapsed_ms: int = 0
    http_status: int = 200
    endpoint: str = ""
    lane: str = "interactive"

    def to_dict(self, *, include_content: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": True,
            "model": self.model,
            "finish_reason": self.finish_reason,
            "usage": dict(self.usage),
            "elapsed_ms": self.elapsed_ms,
            "http_status": self.http_status,
            "endpoint": strip_url_credentials(self.endpoint),
            "lane": self.lane,
            "content_chars": len(self.content),
            "reasoning_chars": len(self.reasoning_content),
        }
        if include_content:
            data["content"] = self.content
            if self.reasoning_content:
                data["reasoning_content"] = self.reasoning_content
        return data


def sanitize_detail(text: str, *, limit: int = 500) -> str:
    cleaned = _SECRET_SANITIZE_RE.sub("[REDACTED]", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def strip_url_credentials(url: str) -> str:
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
            line = line[len("export "):].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def _first_present(sources: list[Mapping[str, str]], keys: tuple[str, ...]) -> str | None:
    for source in sources:
        for key in keys:
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _load_oneam_rig_section(home: Path) -> dict[str, Any]:
    config_path = home / ".config/oneam/config.json"
    if not config_path.is_file():
        return {}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rig = raw.get("rig") if isinstance(raw, dict) else None
    return rig if isinstance(rig, dict) else {}


def load_rig_config(
    *,
    env: Mapping[str, str] | None = None,
    env_file: Path | None = None,
    home: Path | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    lane: str | None = None,
    profile: str | None = None,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    timeout_sec: float | None = None,
) -> RigConfig:
    resolved_home = (home or Path.home()).expanduser()
    env_map = dict(os.environ if env is None else env)

    file_values: dict[str, str] = {}
    candidate_env_file = env_file
    if candidate_env_file is None:
        from_env = env_map.get("ONEAM_RIG_ENV_FILE")
        if from_env:
            candidate_env_file = Path(from_env).expanduser()
        else:
            default_env = resolved_home / ".config/oneam/rig.env"
            if default_env.is_file():
                candidate_env_file = default_env
    if candidate_env_file is not None:
        if env_file is not None and not candidate_env_file.is_file():
            raise RigError("config_error", f"env-файл не найден: {candidate_env_file}")
        file_values = parse_env_file(candidate_env_file)

    rig_section = _load_oneam_rig_section(resolved_home)
    sources: list[Mapping[str, str]] = [env_map, file_values]

    resolved_url = (
        base_url
        or _first_present(sources, _URL_KEYS)
        or (rig_section.get("base_url") if isinstance(rig_section.get("base_url"), str) else None)
        or DEFAULT_BASE_URL
    ).strip()

    resolved_key = (
        api_key
        or _first_present(sources, _API_KEY_KEYS)
        or (rig_section.get("api_key") if isinstance(rig_section.get("api_key"), str) else None)
    )

    resolved_model = (
        model
        or _first_present(sources, _MODEL_KEYS)
        or (rig_section.get("model") if isinstance(rig_section.get("model"), str) else None)
        or DEFAULT_MODEL
    ).strip()

    resolved_lane = (lane or env_map.get("ONEAM_RIG_LANE") or "interactive").strip().lower()
    if resolved_lane not in VALID_LANES:
        raise RigError("config_error", f"неизвестная дорожка lane={resolved_lane!r}; допустимы {VALID_LANES}")

    if profile is None:
        profile = "summary" if resolved_lane == "background" else "interactive"
    if profile not in TASK_PROFILES:
        raise RigError("config_error", f"неизвестный профиль {profile!r}")
    default_effort, default_tokens = TASK_PROFILES[profile]
    resolved_effort = default_effort if reasoning_effort is None else reasoning_effort
    if resolved_effort is not None:
        resolved_effort = resolved_effort.strip().lower()
        if resolved_effort not in VALID_REASONING_EFFORTS:
            raise RigError(
                "config_error",
                f"неизвестный reasoning_effort={resolved_effort!r}; допустимы {VALID_REASONING_EFFORTS}",
            )

    resolved_max_tokens = default_tokens if max_tokens is None else int(max_tokens)
    if resolved_max_tokens < 1:
        raise RigError("config_error", "max_tokens должен быть положительным целым")

    resolved_timeout = timeout_sec
    if resolved_timeout is None:
        raw_timeout = _first_present(sources, _TIMEOUT_KEYS)
        if raw_timeout is not None:
            try:
                resolved_timeout = float(raw_timeout)
            except ValueError as exc:
                raise RigError("config_error", f"некорректный timeout: {raw_timeout!r}") from exc
        elif isinstance(rig_section.get("timeout_sec"), (int, float)):
            resolved_timeout = float(rig_section["timeout_sec"])
        else:
            resolved_timeout = DEFAULT_TIMEOUT_SEC
    if resolved_timeout <= 0:
        raise RigError("config_error", "timeout_sec должен быть > 0")

    return RigConfig(
        base_url=resolved_url,
        api_key=resolved_key,
        model=resolved_model,
        lane=resolved_lane,
        reasoning_effort=resolved_effort,
        max_tokens=resolved_max_tokens,
        temperature=temperature,
        timeout_sec=resolved_timeout,
    )


def _endpoint_url(base_url: str, suffix: str) -> str:
    trimmed = base_url.rstrip("/")
    if trimmed.endswith(suffix):
        return trimmed
    if suffix == "/chat/completions" and trimmed.endswith("/chat/completions"):
        return trimmed
    if suffix == "/models" and trimmed.endswith("/chat/completions"):
        return trimmed[: -len("/chat/completions")] + "/models"
    return f"{trimmed}{suffix}"


def _build_headers(config: RigConfig, *, include_json: bool = True) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "oneam-rig-client/1.0",
        "X-Rig-Lane": config.lane,
    }
    if include_json:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    return headers


def _extract_http_error_detail(exc: HTTPError) -> str:
    reason = getattr(exc, "reason", "") or ""
    body_text = ""
    try:
        raw = exc.read(2048)
        if raw:
            body_text = raw.decode("utf-8", errors="replace")
    except OSError:
        body_text = ""

    parsed_msg = ""
    if body_text:
        try:
            payload = json.loads(body_text)
        except ValueError:
            parsed_msg = body_text
        else:
            if isinstance(payload, dict):
                err = payload.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    parsed_msg = err["message"]
                elif isinstance(err, str):
                    parsed_msg = err
                elif isinstance(payload.get("detail"), str):
                    parsed_msg = payload["detail"]
                else:
                    parsed_msg = body_text
            else:
                parsed_msg = body_text

    if parsed_msg:
        return f"{reason}: {parsed_msg}" if reason else parsed_msg
    return str(reason or "HTTP error")


def _perform_request(
    req: Request,
    timeout_sec: float,
    opener: Callable[..., Any] = urlopen,
) -> tuple[int, bytes]:
    started = time.monotonic()
    try:
        with opener(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200))
            return status, resp.read()
    except HTTPError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        raise RigError(
            "http_error",
            _extract_http_error_detail(exc),
            http_status=int(exc.code),
            elapsed_ms=elapsed,
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        raise RigError(
            "timeout",
            f"таймаут запроса после {timeout_sec:.1f} с",
            elapsed_ms=elapsed,
        ) from exc
    except URLError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise RigError(
                "timeout",
                f"таймаут соединения после {timeout_sec:.1f} с",
                elapsed_ms=elapsed,
            ) from exc
        raise RigError(
            "connection_error",
            f"не удалось подключиться к {strip_url_credentials(req.full_url)}: {exc.reason}",
            elapsed_ms=elapsed,
        ) from exc


def check_health(
    config: RigConfig,
    *,
    opener: Callable[..., Any] = urlopen,
) -> dict[str, Any]:
    endpoint = _endpoint_url(config.base_url, "/models")
    req = Request(endpoint, headers=_build_headers(config, include_json=False), method="GET")
    started = time.monotonic()
    status, body = _perform_request(req, min(config.timeout_sec, 15.0), opener=opener)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RigError(
            "parse_error",
            "некорректный JSON от /models",
            http_status=status,
            elapsed_ms=elapsed_ms,
        ) from exc

    models: list[str] = []
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        for item in payload["data"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                models.append(item["id"])

    return {
        "ok": True,
        "http_status": status,
        "endpoint": strip_url_credentials(endpoint),
        "elapsed_ms": elapsed_ms,
        "models": models,
    }


def _single_ask(
    prompt: str,
    config: RigConfig,
    *,
    system_prompt: str | None = None,
    opener: Callable[..., Any] = urlopen,
) -> RigResponse:
    endpoint = _endpoint_url(config.base_url, "/chat/completions")
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    body_obj: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "max_tokens": config.max_tokens,
    }
    if config.temperature is not None:
        body_obj["temperature"] = config.temperature
    if config.reasoning_effort is not None:
        body_obj["reasoning_effort"] = config.reasoning_effort

    data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    req = Request(endpoint, data=data, headers=_build_headers(config), method="POST")

    started = time.monotonic()
    status, raw = _perform_request(req, config.timeout_sec, opener=opener)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RigError(
            "parse_error",
            "ответ сервера не является валидным JSON",
            http_status=status,
            elapsed_ms=elapsed_ms,
        ) from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list) or not payload["choices"]:
        raise RigError(
            "parse_error",
            "в ответе отсутствует непустой список choices",
            http_status=status,
            elapsed_ms=elapsed_ms,
        )

    choice = payload["choices"][0]
    if not isinstance(choice, dict):
        raise RigError("parse_error", "некорректный формат choices[0]", http_status=status, elapsed_ms=elapsed_ms)

    finish_reason = choice.get("finish_reason")
    if finish_reason is not None:
        finish_reason = str(finish_reason)

    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    if content is None:
        content = ""
    elif not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)

    reasoning = message.get("reasoning_content")
    if reasoning is None:
        reasoning = message.get("reasoning")
    if reasoning is None:
        reasoning = ""
    elif not isinstance(reasoning, str):
        reasoning = json.dumps(reasoning, ensure_ascii=False)

    usage_raw = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    usage = {
        key: int(usage_raw[key])
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if isinstance(usage_raw.get(key), (int, float))
    }

    return RigResponse(
        content=content,
        reasoning_content=reasoning,
        finish_reason=finish_reason,
        model=str(payload.get("model") or config.model),
        usage=usage,
        elapsed_ms=elapsed_ms,
        http_status=status,
        endpoint=endpoint,
        lane=config.lane,
    )


def ask_rig(
    prompt: str,
    config: RigConfig,
    *,
    system_prompt: str | None = None,
    retry_on_length_max_tokens: int | None = None,
    fail_on_length: bool = True,
    opener: Callable[..., Any] = urlopen,
) -> RigResponse:
    if not prompt or not prompt.strip():
        raise RigError("config_error", "пустой промпт")

    response = _single_ask(prompt, config, system_prompt=system_prompt, opener=opener)

    if (
        response.finish_reason == "length"
        and (not response.content.strip() or fail_on_length)
        and retry_on_length_max_tokens is not None
        and retry_on_length_max_tokens > config.max_tokens
    ):
        bigger_config = RigConfig(
            base_url=config.base_url,
            api_key=config.api_key,
            model=config.model,
            lane=config.lane,
            reasoning_effort=config.reasoning_effort,
            max_tokens=retry_on_length_max_tokens,
            temperature=config.temperature,
            timeout_sec=config.timeout_sec,
        )
        response = _single_ask(prompt, bigger_config, system_prompt=system_prompt, opener=opener)

    if not response.content.strip():
        if response.finish_reason == "length":
            raise RigError(
                "length_truncated",
                f"пустой content при finish_reason=length (reasoning_chars={len(response.reasoning_content)}, max_tokens={config.max_tokens})",
                http_status=response.http_status,
                finish_reason="length",
                elapsed_ms=response.elapsed_ms,
            )
        raise RigError(
            "empty_response",
            f"пустой content (finish_reason={response.finish_reason}, reasoning_chars={len(response.reasoning_content)})",
            http_status=response.http_status,
            finish_reason=response.finish_reason,
            elapsed_ms=response.elapsed_ms,
        )

    if fail_on_length and response.finish_reason == "length":
        raise RigError(
            "length_truncated",
            f"ответ обрезан по лимиту токенов (content_chars={len(response.content)})",
            http_status=response.http_status,
            finish_reason="length",
            elapsed_ms=response.elapsed_ms,
        )

    return response


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
