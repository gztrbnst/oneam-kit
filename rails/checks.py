"""Pure stdlib checks for AI mentions, secret leaks, and EOL/BOM hygiene."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
import re
from typing import Iterable

OVERRIDE_RE = re.compile(r"#\s*rails:ok\b", re.IGNORECASE)

# AI mention patterns:
# - English AI tool/vendor names (not preceded by a Unicode letter or digit)
# - Russian standalone uppercase "ИИ" (ignores "КИИ" and lowercase "ии")
# - Russian "нейросет..." (not preceded by a Unicode letter)
AI_MENTION_PATTERNS = (
    re.compile(
        r"(?<![^\W_])(?:claude-session|co-authored-by|claude|codex|anthropic|openai|chatgpt|gpt)",
        re.IGNORECASE | re.UNICODE,
    ),
    re.compile(r"(?<![^\W_])ИИ(?![^\W_])", re.UNICODE),
    re.compile(r"(?<![^\W\d_])нейросет", re.IGNORECASE | re.UNICODE),
)

BINARY_EXTENSIONS = (
    ".zip", ".7z", ".rar", ".gz", ".tgz",
    ".png", ".jpg", ".jpeg", ".gif", ".pdf",
    ".doc", ".docx", ".xls", ".xlsx",
)

SECRET_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")
SECRET_BASENAMES = frozenset({
    ".credentials.json",
    "jira-cred.xml",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
})
SECRET_EXTENSIONS = frozenset({".pem", ".p12", ".pfx", ".key"})

DIFF_SECRET_PATTERNS = (
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)

UNWRAP_RE = re.compile(
    r"getnetworkcredential\s*\(\s*\)"
    r"|convertfrom-securestring\b[^\n;|]*-asplaintext"
    r"|securestringto(?:bstr|globalalloc|cotaskmem)"
    r"|ptrtostring(?:bstr|auto|uni)"
    r"|\bcredread\b",
    re.IGNORECASE,
)

CMD_SECRET_FILE_RE = re.compile(
    r"(?:^|[\\/\s\"'=])(?:[^\\/\s\"'=;|]*\.env(?=$|[\s\"';|)])"
    r"|\.env\.[A-Za-z0-9_-]+(?=$|[\s\"';|)])"
    r"|\.credentials\.json"
    r"|jira-cred\.xml"
    r"|\.codex[\\/]auth\.json"
    r"|id_(?:rsa|ed25519|dsa|ecdsa)(?=$|[\s\"';|)]))",
    re.IGNORECASE,
)

CMD_READ_VERB_RE = re.compile(
    r"(?:^|[\s(]|[\"'])(?:get-content|gc|cat|type|more|less|head|tail|"
    r"select-string|sls|grep|egrep|rg|findstr|sed|awk|format-hex|xxd|od|strings)(?=\s|$)"
    r"|readall(?:text|lines|bytes)|\[(?:system\.)?io\.file\]::read",
    re.IGNORECASE,
)

SECRET_VAR_PART = r"[A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PAT)"
CMD_ENV_PRINT_PATTERNS = (
    re.compile(
        rf"(?:^|[\s;&|(])(?:echo|printf|[Ww]rite-[Oo]utput|[Ww]rite-[Hh]ost)\b[^\n;|]*\$(?:[Ee][Nn][Vv]:)?\{{?{SECRET_VAR_PART}\b",
        re.MULTILINE,
    ),
    re.compile(
        rf"(?:^|[\s;&|(])printenv(?:\s*$|\s*[|;&]|\s+{SECRET_VAR_PART}\b)",
        re.MULTILINE,
    ),
    re.compile(r"(?:^|[;&|\n])\s*env\s*(?:$|[|;&\n])"),
    re.compile(
        rf"(?:get-childitem|gci|dir|ls)\s+(?:-path\s+)?env:(?:\s|$|\*|[|;]|{SECRET_VAR_PART}\b)",
        re.IGNORECASE,
    ),
    re.compile(rf"(?:^|[;\n])\s*\$env:{SECRET_VAR_PART}\s*(?:$|[;\n|])", re.IGNORECASE | re.MULTILINE),
)

UTF8_BOM = b"\xef\xbb\xbf"


def _normalize_path(path: str | Path) -> str:
    norm = str(path).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_binary_path(path: str) -> bool:
    lower = path.lower()
    return any(lower.endswith(ext) for ext in BINARY_EXTENSIONS)


def find_ai_mentions(text: str) -> list[str]:
    matches: list[str] = []
    for pattern in AI_MENTION_PATTERNS:
        matches.extend(m.group(0) for m in pattern.finditer(text))
    return matches


def snippet_around_mention(text: str) -> str:
    idx = -1
    for pattern in AI_MENTION_PATTERNS:
        m = pattern.search(text)
        if m and (idx < 0 or m.start() < idx):
            idx = m.start()
    if idx < 0:
        return text[:80].strip()
    start = max(0, idx - 35)
    end = min(len(text), idx + 55)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"«{prefix}{text[start:end].strip()}{suffix}»"


def check_commit_message(message: str) -> list[str]:
    lines = [line for line in message.splitlines() if not line.lstrip().startswith("#")]
    cleaned = " ".join(part.strip() for part in lines if part.strip())
    if not cleaned or not find_ai_mentions(cleaned):
        return []
    return [f"сообщение коммита содержит упоминание ИИ: {snippet_around_mention(cleaned)}"]


def _parse_diff_file(header: str) -> str:
    # diff --git a/path b/path  or  diff --git "a/path" "b/path"
    m = re.match(r'^diff --git "?a/.*? "?b/(.*?)"?$', header)
    return m.group(1) if m else ""


def check_diff_ai_mentions(
    diff_text: str,
    *,
    include_extensions: tuple[str, ...] | None = None,
    exclude_prefixes: tuple[str, ...] = (),
) -> list[str]:
    norm_exts = tuple(ext.lower() for ext in include_extensions) if include_extensions else None
    norm_excludes = tuple(p.replace("\\", "/").lstrip("./").lower() for p in exclude_prefixes if p)
    hits: list[str] = []
    commit = ""
    current_file = ""
    in_hunk = False

    for line in diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("\x1d"):
            commit = line[1:].strip()
            in_hunk = False
            continue
        if line.startswith("diff --git "):
            current_file = _parse_diff_file(line)
            in_hunk = False
            continue
        if line.startswith("@@"):
            lower_file = current_file.lower()
            allowed = not _is_binary_path(current_file)
            if allowed and norm_exts is not None:
                allowed = any(lower_file.endswith(ext) for ext in norm_exts)
            if allowed and norm_excludes:
                allowed = not any(lower_file.startswith(prefix) for prefix in norm_excludes)
            in_hunk = allowed
            continue
        if not in_hunk or not line.startswith("+") or line.startswith("+++ "):
            continue
        added = line[1:]
        if find_ai_mentions(added):
            prefix = f"{commit} " if commit else ""
            hits.append(f"{prefix}{current_file}: +{snippet_around_mention(added)}")
    return hits


def is_secret_path(path: str | Path, allowlist: Iterable[str] = ()) -> bool:
    norm = _normalize_path(path)
    lower = norm.lower()
    for pattern in allowlist:
        p = _normalize_path(pattern).lower()
        if lower == p or fnmatch(lower, p):
            return False

    name = lower.rsplit("/", 1)[-1]
    if any(name.endswith(sfx) for sfx in SECRET_EXAMPLE_SUFFIXES):
        return False
    if name == ".env" or name.endswith(".env") or name.startswith(".env."):
        return True
    if name in SECRET_BASENAMES:
        return True
    if lower == ".codex/auth.json" or lower.endswith("/.codex/auth.json"):
        return True
    if any(name.endswith(ext) for ext in SECRET_EXTENSIONS):
        return True
    return False


def check_staged_secret_paths(paths: Iterable[str], allowlist: Iterable[str] = ()) -> list[str]:
    allow = tuple(allowlist)
    hits = []
    for path in paths:
        if is_secret_path(path, allow):
            hits.append(f"запрещено коммитить файл с секретами: {path}")
    return hits


def check_diff_secrets(diff_text: str) -> list[str]:
    hits: list[str] = []
    current_file = ""
    in_hunk = False

    for line in diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("diff --git "):
            current_file = _parse_diff_file(line)
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = not _is_binary_path(current_file)
            continue
        if not in_hunk or not line.startswith("+") or line.startswith("+++ "):
            continue
        added = line[1:]
        for label, pattern in DIFF_SECRET_PATTERNS:
            if pattern.search(added):
                hits.append(f"{current_file}: обнаружен {label} в добавленной строке")
                break
    return hits


def check_command_secrets(cmd: str) -> list[str]:
    if not cmd or OVERRIDE_RE.search(cmd):
        return []
    if UNWRAP_RE.search(cmd):
        return ["команда раскрывает учётные данные или SecureString в открытый текст"]
    for segment in re.split(r"\n|;|\||&&", cmd):
        if CMD_SECRET_FILE_RE.search(segment) and CMD_READ_VERB_RE.search(segment):
            if not any(sfx in segment.lower() for sfx in SECRET_EXAMPLE_SUFFIXES):
                return ["команда читает файл с секретами в вывод сессии"]
    for pattern in CMD_ENV_PRINT_PATTERNS:
        if pattern.search(cmd):
            return ["команда печатает переменные окружения с секретами"]
    return []


@dataclass(frozen=True)
class Shape:
    bom: bool
    crlf: int
    lf: int


@dataclass(frozen=True)
class Target:
    bom: bool
    eol: str | None


def shape_of(data: bytes) -> Shape:
    bom = data.startswith(UTF8_BOM)
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    return Shape(bom=bom, crlf=crlf, lf=lf)


def describe_shape(shape: Shape) -> str:
    bom_str = "с BOM" if shape.bom else "без BOM"
    if shape.crlf and shape.lf:
        eol_str = f"смесь {shape.crlf} CRLF / {shape.lf} LF"
    elif shape.lf:
        eol_str = "LF"
    elif shape.crlf:
        eol_str = "CRLF"
    else:
        eol_str = "без переносов"
    return f"{bom_str}, {eol_str}"


def target_shape(path: str | Path, before: Shape | None, after: Shape) -> Target | None:
    lower = str(path).lower()
    if lower.endswith(".sh"):
        return Target(bom=False, eol="lf")
    if lower.endswith((".bat", ".cmd")):
        return Target(bom=after.bom, eol="crlf")
    if lower.endswith((".ps1", ".psm1")):
        if before is None:
            return None
        if before.crlf and not before.lf:
            eol = "crlf"
        elif before.lf and not before.crlf:
            eol = "lf"
        else:
            eol = None
        return Target(bom=before.bom or after.bom, eol=eol)
    return None


def needs_repair(target: Target, shape: Shape) -> bool:
    if target.bom != shape.bom:
        return True
    if target.eol == "crlf" and shape.lf > 0:
        return True
    if target.eol == "lf" and shape.crlf > 0:
        return True
    return False


def _decode_strict_utf8(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    body = data[3:] if data.startswith(UTF8_BOM) else data
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if text.encode("utf-8") != body:
        return None
    return text


def check_eol_bytes(path: str | Path, data: bytes, *, baseline_bytes: bytes | None = None) -> str | None:
    if _decode_strict_utf8(data) is None:
        return None
    before = shape_of(baseline_bytes) if baseline_bytes is not None and _decode_strict_utf8(baseline_bytes) is not None else None
    after = shape_of(data)
    target = target_shape(path, before, after)
    if target is None or not needs_repair(target, after):
        return None
    expected_parts = ["с BOM" if target.bom else "без BOM"]
    if target.eol:
        expected_parts.append(target.eol.upper())
    return f"{path}: неверные кодировка/EOL ({describe_shape(after)}; ожидается {', '.join(expected_parts)})"


def repair_eol_bytes(path: str | Path, data: bytes, *, baseline_bytes: bytes | None = None) -> bytes | None:
    text = _decode_strict_utf8(data)
    if text is None:
        return None
    before = shape_of(baseline_bytes) if baseline_bytes is not None and _decode_strict_utf8(baseline_bytes) is not None else None
    after = shape_of(data)
    target = target_shape(path, before, after)
    if target is None or not needs_repair(target, after):
        return None

    if target.eol == "crlf":
        fixed_text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    elif target.eol == "lf":
        fixed_text = text.replace("\r\n", "\n")
    else:
        fixed_text = text
    prefix = UTF8_BOM if target.bom else b""
    return prefix + fixed_text.encode("utf-8")


def fix_eol_file(
    path: Path,
    *,
    baseline_bytes: bytes | None = None,
    check_only: bool = False,
) -> tuple[bool, str | None]:
    data = path.read_bytes()
    issue = check_eol_bytes(path, data, baseline_bytes=baseline_bytes)
    if issue is None:
        return False, None
    if check_only:
        return True, issue
    repaired = repair_eol_bytes(path, data, baseline_bytes=baseline_bytes)
    if repaired is None:
        return False, None
    path.write_bytes(repaired)
    return True, issue
