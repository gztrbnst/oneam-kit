# OneAM Kanban (`oneam kanban`)

Платформо-независимый адаптер канбана (замена «Пульта») поверх единого инстанса **Vikunja** (`REST API v1`). Агенты работают через нейтральный CLI `oneam kanban`, не привязываясь к API конкретного бэкенда.

## Конфигурация

Приоритет загрузки: **CLI-флаги > переменные окружения > `~/.config/oneam/kanban.env` > `~/.config/oneam/config.json` (`kanban`)**.

Пример `~/.config/oneam/kanban.env` (`chmod 600`):

```bash
ONEAM_KANBAN_URL=https://vikunja.example.org
ONEAM_KANBAN_TOKEN=tk_...
ONEAM_KANBAN_PROJECT=1C-Work
ONEAM_KANBAN_NEEDS_HUMAN_LABEL=needs-human
ONEAM_KANBAN_WEBHOOK_SECRET=replace-with-random-secret
```

Рекомендуется создавать в Vikunja **scoped API token**, ограниченный только агентскими проектами (`1C-Work`, `1C-Infra`, `OneAM`), чтобы не давать агентам доступ к личным проектам.

## PII-гейт (жёсткое правило)

Любая запись (`create`, `update`, `comment`, `needs-human --comment`) проходит через встроенный PII-гейт (`kanban/pii.py`).
Блокируются (код возврата `2`):
- email-адреса и номера телефонов;
- СНИЛС, ИНН, паспортные данные, номера банковских карт;
- секреты и токены (JWT, `Bearer`, `sk-...`, `ghp_...`, `tk_...`, приватные ключи);
- ФИО после явных маркеров (`ФИО:`, `клиент:`, `сотрудник:`, `заявитель:`).

Разрешены обезличенные ссылки: `jira PROJ-123`, `сд 12345`, `sppr 456`. Они автоматически извлекаются в поле `external_refs` и попадают в отчёт `oneam kanban report`.

Автономная проверка текста:

```bash
oneam kanban pii-check --text "Исправить выгрузку по сд 12345 (jira ERP-42)"
```

## Основные команды

```bash
# Проверка соединения и списка проектов
oneam kanban health --json
oneam kanban projects

# Просмотр и поиск задач
oneam kanban list --project 1C-Work --open
oneam kanban list --project 1C-Work --label needs-human
oneam kanban get 42 --comments

# Создание, обновление, перемещение и комментарии
oneam kanban create --project 1C-Work --title "СД 12345: проверить обработку" --label 1c
oneam kanban update 42 --priority 3
oneam kanban move 42 --bucket "В работе"
oneam kanban comment 42 --text "Правка подготовлена по jira ERP-42"

# Многострочные тексты (надёжно на Windows без обрезки шеллом, UTF-8 / UTF-8-BOM):
oneam kanban comment 42 --text-file report.md
oneam kanban comment 42 --text - < report.md
oneam kanban create --project 1C-Infra --title "Задача" --description-file body.md
oneam kanban needs-human 42 --comment-file question.md

# Передача вопроса человеку и снятие ожидания
oneam kanban needs-human 42 --bucket "Ждёт человека" --comment "Уточнить период выгрузки по сд 12345"
oneam kanban needs-human 42 --clear

# Срез для отчёта (1C-Work -> otchet)
oneam kanban report --project 1C-Work --since 2026-12-01 --format md
oneam kanban report --project 1C-Work --format json
```

## Вебхук Vikunja → `oneam bridge`

Когда человек отвечает в комментарии или снимает `needs-human`, Vikunja отправляет webhook, который транслируется в локальную SQLite-шину `session-bridge 2.0` (`bridge/`) с идемпотентностью по `event + task_id + comment_id`.

- Маршрутизация получателя: если в комментарии или описании есть тег `[agent:<name>]`, сообщение уходит агенту `<name>`; иначе — `--recipient` (по умолчанию `coordinator`).
- Разовая обработка (stdin / файл):
  ```bash
  oneam kanban webhook-handle --file event.json --recipient coordinator --json
  ```
- Постоянный локальный HTTP-приёмник (`127.0.0.1:8768`, проверка `X-Vikunja-Signature`):
  ```bash
  oneam kanban webhook-serve --host 127.0.0.1 --port 8768 --recipient coordinator
  ```

## Таблица портов по умолчанию (OneAM)

| Сервис | Команда | Порт по умолчанию | Назначение |
| --- | --- | --- | --- |
| Session Bridge HTTP | `oneam bridge serve` | `8766` | Межмашинная шина сообщений |
| Remote MCP HTTP | `oneam mcp serve` | `8767` | Streamable HTTP MCP для веб-чатов |
| Kanban Webhook HTTP | `oneam kanban webhook-serve` | `8768` | Приёмник вебхуков Vikunja (переопределяется `--port`) |
