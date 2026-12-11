"""Platform-agnostic kanban adapter (Vikunja REST API v1 + PII gate + bridge webhook)."""

from .config import (
    DEFAULT_NEEDS_HUMAN_LABEL,
    DEFAULT_PROVIDER,
    DEFAULT_TIMEOUT_SEC,
    KanbanConfig,
    KanbanError,
    load_config,
    sanitize_detail,
    strip_url_credentials,
)
from .pii import PiiFinding, PiiViolationError, assert_no_pii, check_pii
from .provider import (
    KanbanComment,
    KanbanLabel,
    KanbanProject,
    KanbanProvider,
    KanbanTask,
    extract_external_refs,
    format_report_markdown,
)
from .vikunja import VikunjaProvider, create_provider
from .webhook import handle_webhook_event, serve_webhook, verify_signature

__all__ = [
    "DEFAULT_NEEDS_HUMAN_LABEL",
    "DEFAULT_PROVIDER",
    "DEFAULT_TIMEOUT_SEC",
    "KanbanComment",
    "KanbanConfig",
    "KanbanError",
    "KanbanLabel",
    "KanbanProject",
    "KanbanProvider",
    "KanbanTask",
    "PiiFinding",
    "PiiViolationError",
    "VikunjaProvider",
    "assert_no_pii",
    "check_pii",
    "create_provider",
    "extract_external_refs",
    "format_report_markdown",
    "handle_webhook_event",
    "load_config",
    "sanitize_detail",
    "serve_webhook",
    "strip_url_credentials",
    "verify_signature",
]
