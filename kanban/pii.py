"""Strict PII & secret gate before writing anything to an external kanban board."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

from .config import KanbanError


@dataclass(frozen=True)
class PiiFinding:
    rule: str
    field: str
    masked: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "field": self.field,
            "masked": self.masked,
            "reason": self.reason,
        }


class PiiViolationError(KanbanError):
    """Raised when outbound kanban text contains suspected PII or secrets."""

    def __init__(self, findings: list[PiiFinding]) -> None:
        self.pii_findings = list(findings)
        rules = ", ".join(sorted({f.rule for f in findings}))
        super().__init__(
            "pii-blocked",
            f"запись заблокирована PII-гейтом ({rules}): в Vikunja допускаются только обезличенные ссылки (сд, jira, sppr)",
            findings=[f.to_dict() for f in findings],
        )


def _mask(value: str) -> str:
    clean = re.sub(r"\s+", " ", value).strip()
    if len(clean) <= 6:
        return "***"
    return f"{clean[:2]}***{clean[-2:]}"


_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "email",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "обнаружен email-адрес",
    ),
    (
        "phone",
        re.compile(
            r"(?<!\w)(?:\+7|8)[\s\-()]*9\d{2}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)|"
            r"(?<!\w)\+[1-9]\d{0,2}[\s\-()]*\d{2,4}[\s\-()]*\d{3,4}[\s\-]*\d{2,4}(?!\d)"
        ),
        "обнаружен номер телефона",
    ),
    (
        "snils",
        re.compile(r"(?<!\d)\d{3}-\d{3}-\d{3}\s\d{2}(?!\d)"),
        "обнаружен СНИЛС",
    ),
    (
        "inn",
        re.compile(r"(?i)(?:инн|inn)\s*[:#№\-]?\s*\d{10}(?:\d{2})?\b"),
        "обнаружен ИНН",
    ),
    (
        "passport",
        re.compile(r"(?i)(?:паспорт|passport)\s*[:#№\-]?\s*\d{2}\s?\d{2}\s*[№#]?\s*\d{6}\b"),
        "обнаружены паспортные данные",
    ),
    (
        "bank-card",
        re.compile(r"(?<!\d)(?:\d{4}[\s\-]){3}\d{4}(?!\d)"),
        "обнаружен номер банковской карты",
    ),
    (
        "secret",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
            r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b|"
            r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}\b|"
            r"\bAKIA[0-9A-Z]{16}\b|"
            r"\btk_[A-Za-z0-9_\-]{20,}\b|"
            r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b|"
            r"(?i:\bBearer\s+[A-Za-z0-9._\-]{20,})\b|"
            r"(?i:\b(?:password|passwd|api[_-]?key|access[_-]?token|secret[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{8,})"
        ),
        "обнаружен секрет или токен",
    ),
    (
        "fio-marker",
        re.compile(
            r"(?i)\b(?:фио|заявитель|клиент|сотрудник|пользователь|контакт)\s*[:\-]\s*"
            r"[А-ЯЁ][а-яё]{1,30}\s+[А-ЯЁ][а-яё]{1,30}(?:\s+[А-ЯЁ][а-яё]{1,30})?"
        ),
        "обнаружено ФИО/имя персоны после маркера",
    ),
)


def _luhn_valid(raw_number: str) -> bool:
    digits = [int(ch) for ch in raw_number if ch.isdigit()]
    if len(digits) != 16:
        return False
    total = 0
    for idx, digit in enumerate(reversed(digits)):
        if idx % 2 == 1:
            doubled = digit * 2
            total += doubled - 9 if doubled > 9 else doubled
        else:
            total += digit
    return total % 10 == 0


def check_pii(fields: Mapping[str, str | None]) -> list[PiiFinding]:
    """Scan named text fields for PII or secrets. Returns list of findings."""
    findings: list[PiiFinding] = []
    for field_name, raw_value in fields.items():
        if not raw_value:
            continue
        text = str(raw_value)
        for rule_name, pattern, reason in _RULES:
            for match in pattern.finditer(text):
                if rule_name == "bank-card" and not _luhn_valid(match.group(0)):
                    continue
                findings.append(
                    PiiFinding(
                        rule=rule_name,
                        field=field_name,
                        masked=_mask(match.group(0)),
                        reason=reason,
                    )
                )
    return findings


def assert_no_pii(fields: Mapping[str, str | None]) -> None:
    """Raise PiiViolationError if any field contains suspected PII or secrets."""
    findings = check_pii(fields)
    if findings:
        raise PiiViolationError(findings)


_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)


def redact_pii(text: str, *, placeholder: str = "[REDACTED]") -> str:
    """Replace suspected PII and secrets in text using the canonical rules."""
    if not text:
        return text
    result = _PRIVATE_KEY_BLOCK_RE.sub(placeholder, str(text))
    for rule_name, pattern, _reason in _RULES:
        if rule_name == "bank-card":
            result = pattern.sub(
                lambda m: placeholder if _luhn_valid(m.group(0)) else m.group(0),
                result,
            )
        else:
            result = pattern.sub(placeholder, result)
    return result
