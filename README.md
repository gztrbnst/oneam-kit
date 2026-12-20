# OneAM Kit

**One Assistant Memory (OneAM Kit)** — платформо-независимая система долговременной памяти, контроля качества и межсессионной координации для AI-агентов (Antigravity, Claude Code, Codex, Hermes, OpenCode и локальных LLM).

Решает четыре типовые проблемы работы с кодинг-агентами:
1. **Потеря контекста между чатами** → структурированная Markdown LLM-Wiki + буфер `handoff` с жёсткими лимитами (≤ 8 КБ, ≤ 7 дней) и автоматической подгрузкой на `SessionStart`.
2. **Зоопарк инструментов** → принцип *«толстый нейтральный слой (`oneam` CLI) + тонкие адаптеры харнессов»*.
3. **Утечки секретов, чувствительных данных и сломанные переводы строк** → единые Git-рельсы (`oneam rails`) и встроенный фильтр (`oneam kanban`).
4. **Асинхронная координация между сессиями и машинами** → локальная SQLite-шина (`oneam bridge`), GitHub Issues и адаптер канбана (Vikunja) с вебхуками.

> Подробное описание слоёв памяти, модели событий и границ безопасности — в **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## Быстрый старт

Требуются **Bash** и **Python 3.10+** (внешних Python-зависимостей нет).

```sh
git clone https://github.com/gztrbnst/oneam-kit.git oneam-kit
cd oneam-kit

# 1. Установить навыки, CLI и инициализировать Markdown Vault
./install.sh --all --target antigravity --init-vault "$HOME/OneAM"

# 2. (Опционально) установить Git-рельсы безопасности
./install.sh --rails
oneam rails install --repo /path/to/your/project

# 3. Проверить установку и текущий контекст
oneam doctor
oneam context
```

### Поддерживаемые харнессы (`--target`)

| Флаг | Что делает установщик | Подробности |
| :--- | :--- | :--- |
| `--target antigravity` | Устанавливает плагин, навыки и хук `SessionStart` | — |
| `--target claude` | Подключает навыки и выдаёт фрагмент `SessionStart` | [adapters/claude-code/README.md](adapters/claude-code/README.md) |
| `--target codex` | Подключает навыки, хук `SessionStart` и шаблон `AGENTS.md` | [adapters/codex/README.md](adapters/codex/README.md) |
| `--target hermes` | Подключает навыки в `~/.hermes/skills` (поддержка `--hermes-profile`) | [adapters/hermes/README.md](adapters/hermes/README.md) |
| `--target opencode` | Подключает навыки в `~/.config/opencode/skills` и шаблон `AGENTS.md` | [adapters/opencode/README.md](adapters/opencode/README.md) |

Модули установки:
- `--memory` *(по умолчанию)* — `oneam-handoff`, `oneam-wiki`, `oneam-lint`.
- `--kit` — `delegate-router`, `review-diff`, `verify-before-done`.
- `--hq` — `hq-triage`, а также `hq-snapshot` и `oneam-sync-labels` в `~/.local/bin/`.
  Для `hq-snapshot` в сессии без записи в SQLite можно включить `"hq_snapshot_loopback": true` в `~/.config/oneam/config.json`, если доступен доверенный Bridge на `127.0.0.1:8766`. Явный URL имеет приоритет, затем `ONEAM_BRIDGE_DB`. По умолчанию используется SQLite. Сводка выводит до 20 строк, `200+` означает не менее 200 входящих. При `DEGRADED` старый HTTP-сервер не учитывает `needs-review`.
- `--all` — все три модуля сразу.

---

## Основные команды `oneam`

### Память, диагностика и запуск агентов
```sh
oneam context [PATH] [--json]        # Показать handoff, открытые Issues, очередь bridge и kanban
oneam doctor [--strict]              # Проверить конфиг, индекс vault, навыки и свежесть handoff
oneam go <codex|hermes|agy|claude|opencode> [project] [--dry-run] [-- EXTRA...]
```

### Рельсы безопасности (`oneam rails`)
```sh
oneam rails install --repo /path/to/repo    # или --global (core.hooksPath)
oneam rails check --staged --ai-mentions    # Проверка staged diff на секреты, EOL/BOM, упоминания ИИ
oneam rails check --command 'cat .env'      # Проверка shell-команды на чтение секретов
oneam rails eol-fix script.sh tool.bat      # Безопасная нормализация переводов строк
```
Для разового пропуска Git-хука используется `ONEAM_RAILS_SKIP=1`.

### Межсессионная шина (`oneam bridge`)
```sh
oneam bridge register --session dev-1 --harness codex --role dev --workspace .
oneam bridge list --json
oneam bridge send --from coord-1 --to dev-1 --topic task-42 --revision 1 --message "Проверить сборку"
oneam bridge offer --to dev-1 --json
oneam bridge ack --to dev-1 --id <msg_id>
oneam bridge send --from coord-1 --to dev-1 --kind stop --message "Ждём уточнение требований"
oneam bridge stops --to dev-1 --json
oneam bridge cancel --actor coord-1 --id <stop_id> --reason "Уточнение получено"
oneam bridge serve --host 127.0.0.1 --port 8766 --token "$ONEAM_BRIDGE_TOKEN"
oneam bridge health --url http://127.0.0.1:8766 --token "$ONEAM_BRIDGE_TOKEN" --json
```

Для многострочного сообщения в Windows используйте файл UTF-8. При вызове через `oneam.cmd` аргумент `--message` может потерять всё после первой строки ещё до запуска Python. В PowerShell для файла UTF-8 **без BOM** можно проверить целостность перед отправкой.

```powershell
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath .\report.txt).Hash
oneam bridge send --from coord-1 --to dev-1 --message-sha256 $hash --message-file .\report.txt
```

Выберите один источник: `--message`, `--message-file PATH` или `--stdin` (также `--message-file -`). В Bash подойдёт `oneam bridge send --from coord-1 --to dev-1 --stdin < report.txt`. Файл и stdin читаются как UTF-8 до конца, начальный BOM удаляется. Пробелы, LF, CRLF и последний перенос сохраняются. Лимит составляет 12 000 символов. При несовпадении необязательного `--message-sha256` отправка отменяется. Хеш считается по тексту в UTF-8 без BOM. Для точного сохранения переносов в PowerShell предпочтителен файл, поскольку текстовый конвейер может менять окончания строк.
Для межмашинного моста запустите `oneam bridge serve` на хосте-хабе (вне loopback обязателен `ONEAM_BRIDGE_TOKEN`), а на удалённой машине задайте `~/.config/oneam/bridge.env` (`ONEAM_BRIDGE_URL`, `ONEAM_BRIDGE_TOKEN`) — все команды `oneam bridge` и `SessionStart` автоматически начнут работать через HTTP API.
Для интеграции с опциональным внешним CLI-мостом `oneam-bridge` (если он установлен отдельно и доступен в `PATH` или через `ONEAM_BRIDGE_BIN`) предусмотрены подкоманды `oneam bridge ext-pull` и `oneam bridge ext-push`.

### Канбан и фильтр утечек (`oneam kanban`)
Подробная настройка Vikunja, фильтра утечек и вебхуков — в [docs/kanban.md](docs/kanban.md).
```sh
oneam kanban health --json
oneam kanban list --project Work --open
oneam kanban create --project Work --title "Ticket #12345: обновить парсер конфига" --label backend
oneam kanban needs-human 42 --bucket "Ждёт человека" --comment "Уточнить период по ticket #12345"
oneam kanban report --project Work --since 2026-12-01 --format md
oneam kanban webhook-serve --host 127.0.0.1 --port 8765 --recipient coordinator
```

### Клиент локальных LLM (`oneam rig`)
Универсальный клиент для любых OpenAI-совместимых локальных эндпоинтов (`llama.cpp`, `vLLM`, `Ollama`, `LM Studio` и др.):
```sh
oneam rig health --json
oneam rig ask --profile summary --prompt "Суммаризируй лог" --input-file ./run.log --max-tokens 8192 --out-file ./summary.md
```

Профили для `oneam rig ask --profile` и PowerShell `-TaskProfile` задают глубину рассуждений и лимит ответа.

| Профиль | Задачи | reasoning_effort | max_tokens |
|---|---|---|---:|
| summary | Сводки и auto-handoff | low | 8192 |
| extract | Извлечение и классификация | none | 4096 |
| interactive | Интерактивные роли | low | 16384 |
| review | Анализ и ревью | high | 32768 |

Без профиля дорожка background выбирает summary, остальные запросы используют interactive. Для классификации и ревью укажите профиль явно. Параметры `--reasoning-effort` и `--max-tokens` по отдельности переопределяют профиль. Значение `none` передаётся серверу явно. Auto-handoff при обрезке повторяет запрос один раз с лимитом 16384.
При `finish_reason=length` клиент по умолчанию отклоняет даже непустой ответ. Если задан увеличенный лимит `--retry-on-length`, клиент повторяет запрос один раз с прежним `reasoning_effort`. При повторной обрезке возвращается ошибка `length_truncated`.
Приоритет конфигурации: CLI-флаги → переменные окружения (`ONEAM_RIG_URL`, `ONEAM_RIG_API_KEY`, `ONEAM_RIG_MODEL`) → `~/.config/oneam/rig.env` → `~/.config/oneam/config.json` (`rig`) → `http://127.0.0.1:8080/v1`. Для Windows есть PowerShell-обёртка `rig_client/ask-rig.ps1`.

### Контракт адаптеров (`oneam adapter`)
```sh
oneam adapter list --json
oneam adapter show opencode --json
oneam adapter render opencode --profile safe-cloud --out ./AGENTS.md
```

---

## Проверка vault и автотесты

Проверка целостности Markdown Vault (режим чтения):
```sh
python3 skills/memory/oneam-lint/scripts/lint_vault.py --scope all
```

Запуск всех автотестов репозитория:
```sh
python3 -m unittest discover -s tests -q
```

---

## Документация

- [ARCHITECTURE.md](ARCHITECTURE.md) — архитектура, слои памяти, модель событий и границы безопасности.
- [docs/harness-contract.md](docs/harness-contract.md) — контракт харнессов и профили (`safe-cloud` / `local-full`).
- [docs/kanban.md](docs/kanban.md) — настройка Vikunja, фильтра утечек и вебхуков в `oneam bridge`.
- [docs/task-transfer.md](docs/task-transfer.md) — стандарт передачи задач из штаба в проектные репозитории через GitHub Issues.
- [docs/new-project.md](docs/new-project.md) — чеклист подключения нового проекта к OneAM.

## Лицензия

[MIT](LICENSE)
