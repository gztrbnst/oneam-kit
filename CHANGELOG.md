# Changelog

Все заметные изменения в OneAM фиксируются в этом файле.
Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/), нумерация версий следует [SemVer](https://semver.org/).

## [0.2.0] - 2026-12-15

### Added
- **Единый источник версии (`VERSION`) и `CHANGELOG.md`** для релизной гигиены и тегирования (`v0.2.0`).
- **Windows CI-матрица** (`windows-latest` в `.github/workflows/ci.yml`) и Windows-совместимость юнит-тестов (`USERPROFILE`, `.cmd`-обёртки тестовых команд, UTF-8 `subprocess.run`, корректное закрытие SQLite-соединений, skip POSIX `install.sh` тестов на Windows).
- **Структурное сжатие L1-handoff (`fit_handoff_to_budget`)** в `handoff_auto/core.py`: при превышении `handoff_max_bytes` сжимает раздутые средние секции, добавляет указатель на `archive/handoffs/` и `log/`, всегда сохраняет все обязательные секции (особенно `## Следующий шаг`) и валидирует результат после сжатия (fail-closed через `IncompleteHandoffError`).
- **Session Bridge 2.0** (`bridge/`): SQLite-очередь + HTTP-транспорт (`8766`), `offer`/`ack`/`cancel`/sticky `STOP`, расширяемый ростер `load_known_agents()` (`config.json` + `fleet-roster.md`).
- **Remote MCP HTTP-сервер** (`mcp_server/`, порт `8767`): Streamable HTTP JSON-RPC 2.0, OAuth 2.1 + PKCE + RFC 7591/8414/9728, PII-редакция.
- **OneAM Rails & Verify Gate** (`rails/`, `skills/kit/verify-before-done/`): git-хуки (`pre-commit`, `commit-msg`, `pre-push`) с защитой от секретов, EOL и AI-упоминаний, плюс облегчённый гейт верификации тестов.
- **Таблица дефолтных портов** в `docs/kanban.md` (`8766` Bridge, `8767` MCP, `8768` Kanban Webhook).

### Changed
- **Порт по умолчанию для `oneam kanban webhook-serve`** сдвинут с `8765` на `8768` (`DEFAULT_WEBHOOK_PORT`), чтобы избежать коллизии с локальными MCP-серверами; порт по-прежнему переопределяется флагом `--port`.
- **SessionStart-хуки** (`adapters/antigravity/hooks.json`, `adapters/claude-code/hooks.snippet.json`, `adapters/codex/hooks.snippet.json`) используют fallback-цепочку `python3 || python || py -3`.
- **Промпт `make_rig_generator()`** в `handoff_auto/core.py` явно требует вытеснять устаревшие/закрытые детали со ссылкой на `archive/handoffs/` и `log/<slug>.md` и ориентироваться на 85% от `max_bytes`.

### Fixed
- **Fail-safe L1-handoff**: оборванный/неполный ответ LLM (или `finish_reason == "length"`) больше не затирает существующий `handoff.md` и не архивирует сессии.
- **Hardening**: закрытие SQLite-хэндлов в `mcp_server/oauth.py`, подсчёт бюджета `offer()` в байтах UTF-8 в `bridge/store.py`, fail-closed `verify_signature()` в `kanban/webhook.py`.
