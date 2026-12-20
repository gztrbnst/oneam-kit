# Кросс-агентный авто-хэндофф (`oneam handoff auto`)

`oneam handoff auto` собирает холодные (неактивные) сессии всех подключённых ИИ-клиентов, группирует их по проектам, обновляет единый проектный handoff через локальную модель (`rig_client` / `oneam rig ask`) и только после успешной записи архивирует обработанные чаты в родных клиентах.

## Инварианты

1. **Единый 2-уровневый проектный handoff.** Если в одном проекте работали и Antigravity, и Codex (или `push`-дельта), их холодные сессии сливаются в один буфер `<root>/<scope>/handoffs/<slug>.md` (Уровень 1, ≤ 8000 байт, с секцией `## Принятые решения`), а при каждом обновлении в `<root>/<scope>/log/<slug>.md` (Уровень 2, append-only) дописывается короткая неизменяемая запись на 5–10 строк.
2. **Очистка перед LLM.** Из транскриптов берутся только реплики `user`/`assistant` (сырые `tool_result`, системные промпты и крупные дампы кода отсекаются), затем текст проходит через единый PII/secret-редактор (`kanban/pii.py`).
3. **Сохранность и лимит.** Предыдущий handoff архивируется в `<root>/<scope>/archive/handoffs/<slug>-YYYY-MM-DD.md` (с сохранением нескольких версий за день), новый файл записывается атомарно и не превышает `handoff_max_bytes` (8000 байт UTF-8).
   В `~/.config/oneam/config.json` параметр `digest_max_chars` задаёт общий лимит входного текста проекта в символах (по умолчанию 10 000). Лимит готовой записки `handoff_max_bytes` задаётся отдельно в байтах UTF-8. Оба значения должны быть положительными целыми числами.
   При генерации CLI и JSON (`projects[].digest`) показывают число отброшенных и сокращённых реплик Codex и Antigravity (`dropped_messages`, `shortened_messages`). Пустые и не поместившиеся сессии учитываются отдельно (`skipped_sessions`) и остаются для следующего запуска без архивации.
   Дайджест сохраняет два последних обращения и ответы в пределах бюджета сессии. При переполнении остаются начало и конец с многоточием. Генератор требует непустой раздел «Последняя тема разговора» с вопросом, результатом и открытым выбором. При сокращении раздел сохраняется целиком. Если места недостаточно, запись отменяется. Полная очищенная сводка при сокращении сохраняется в архиве как `<slug>-full-<timestamp_ns>.md`.
4. **Безопасный порядок и отложенная архивация.** Архивация чатов и запись `state.json` выполняются **только после успешной записи handoff**. Если адаптер не может заархивировать UI-чат сразу (например, `antigravity` из headless `systemd` без RPC), сессия попадает в `~/.local/state/oneam/pending-archive.json` и позже закрывается без вызова LLM командой `oneam handoff prune`. При сбое LLM или записи диска чаты не архивируются.
5. **Безопасный режим по умолчанию.** Без флага `--apply` команда работает в режиме `--dry-run`.

## Примеры CLI

```bash
# Проверить доступность адаптеров
oneam handoff adapters

# Предпросмотр (dry-run по умолчанию)
oneam handoff auto --dry-run --idle-minutes 30

# Обновить handoff по всем проектам и заархивировать холодные сессии
oneam handoff auto --apply

# Обновить только один проект без архивации исходных чатов
oneam handoff auto --apply --project oneam --no-archive --json

# Заархивировать в UI отложенные сессии из pending-archive.json (без вызова LLM)
oneam handoff prune --adapters antigravity --json
```

## Поддерживаемые адаптеры и расширение

| Адаптер | Источник сессий | Архивация |
| --- | --- | --- |
| `antigravity` | `ConversationService/ListConversations` (если есть `ANTIGRAVITY_LS_ADDRESS` и `ANTIGRAVITY_CSRF_TOKEN`) или локальный скан `~/.gemini/antigravity/brain` + `conversation_summaries.db` (с учётом `conversations_fts.archived`) | `ConversationService/UpdateConversation` (`archived: true`) при доступном RPC; иначе `deferred` → `pending-archive.json` → `oneam handoff prune` |
| `codex` | `~/.codex/state_5.sqlite` (`threads`, `archived = 0`) + `rollout_path` | `UPDATE threads SET archived = 1, archived_at = <epoch>` в `state_5.sqlite` |
| `push` | `~/.local/share/oneam/handoff-inbox/<slug>/*.json` (`oneam handoff push` / Remote MCP) | Перемещение JSON-дельты в `handoff-inbox/processed/<slug>/` |

Для добавления нового клиента (например, корпоративного `opencode`) достаточно реализовать подкласс `SessionAdapter` (`handoff_auto/models.py`) и зарегистрировать его через `register_adapter(...)` в `handoff_auto/adapters/__init__.py` без изменения ядра.

---

## Расписание

### Linux (`systemd --user` timer)

Создайте два unit-файла в `~/.config/systemd/user/`:

`~/.config/systemd/user/oneam-handoff-auto.service`:
```ini
[Unit]
Description=OneAM cross-agent auto-handoff for idle sessions
After=network-online.target

[Service]
Type=oneshot
ExecStart=%h/.local/bin/oneam handoff auto --apply --idle-minutes 30 --json
StandardOutput=journal
StandardError=journal
```

`~/.config/systemd/user/oneam-handoff-auto.timer`:
```ini
[Unit]
Description=Run OneAM auto-handoff every 15 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min
RandomizedDelaySec=60
Persistent=true

[Install]
WantedBy=timers.target
```

Активация:
```bash
systemctl --user daemon-reload
systemctl --user enable --now oneam-handoff-auto.timer
systemctl --user list-timers oneam-handoff-auto.timer
```

### Windows Task Scheduler (рабочая ВМ, от обычного пользователя)

Регистрация задачи на каждые 15 минут без прав администратора (PowerShell):

```powershell
$Python = (Get-Command python).Source
$Oneam  = "$env:USERPROFILE\projects\oneam\bin\oneam"

$Action = New-ScheduledTaskAction `
  -Execute $Python `
  -Argument "`"$Oneam`" handoff auto --apply --idle-minutes 30 --json"

$Trigger = New-ScheduledTaskTrigger `
  -Once -At (Get-Date).AddMinutes(2) `
  -RepetitionInterval (New-TimeSpan -Minutes 15) `
  -RepetitionDuration (New-TimeSpan -Days 3650)

$Settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -StartWhenAvailable `
  -MultipleInstances IgnoreNew

Register-ScheduledTask `
  -TaskName "OneAM-Handoff-Auto" `
  -Action $Action `
  -Trigger $Trigger `
  -Settings $Settings `
  -Description "OneAM cross-agent auto-handoff for idle Codex/Antigravity sessions"
```

Проверка:
```powershell
Get-ScheduledTask -TaskName "OneAM-Handoff-Auto" | Get-ScheduledTaskInfo
Start-ScheduledTask -TaskName "OneAM-Handoff-Auto"
```
