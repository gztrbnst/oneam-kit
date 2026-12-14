# Интеграция веб-чатов (Gemini / ChatGPT) с OneAM

Веб-чаты (**Gemini web**, **ChatGPT web**) не имеют локальных транскриптов и API для внешней архивации, поэтому они подключаются к OneAM через три компонента:

1. **Push-адаптер (`oneam handoff push`)** — принимает структурированные дельты веб-сессий (`summary`, `decisions`, `next_step`) в локальный inbox (`~/.local/share/oneam/handoff-inbox/<project>/`). Адаптер `push` встроен в `oneam handoff auto` и сливает дельты в единый `<vault>/personal/handoffs/<project>.md` с соблюдением лимита ≤ 8000 байт и архивированием старой версии.
2. **Remote MCP-сервер (`oneam mcp serve`)** — единый Streamable HTTP JSON-RPC 2.0 сервер на чистом stdlib Python (порт по умолчанию `8767`, авторизация `Authorization: Bearer <ONEAM_MCP_TOKEN>`). Все операции ограничены областью `personal/` и **автоматически маскируют PII и секреты** (`[REDACTED]`).
3. **Read-only зеркало Google Drive (`oneam sync gdrive`)** — собирает очищенный (с маскировкой PII/секретов) срез `personal/index.md` + `personal/handoffs/*.md` (+ выбранные страницы `personal/wiki/`) во временный staging-каталог и синхронизирует его в Google Drive через `rclone`.

---

## 1. Настройка Remote MCP-сервера (`oneam mcp serve`)

Создайте файл `~/.config/oneam/mcp.env` с правами `chmod 600`:

```env
ONEAM_MCP_HOST=127.0.0.1
ONEAM_MCP_PORT=8767
ONEAM_MCP_TOKEN=<сгенерированный_длинный_случайный_токен>
```

Запуск локально:

```bash
oneam mcp serve
oneam mcp health --json
oneam mcp tools
```

> Сервер запрещает бинд на не-loopback адрес (`0.0.0.0`) без заданного `ONEAM_MCP_TOKEN`.
> Для публикации наружу рекомендуется держать сервер на `127.0.0.1:8767`, пробрасывать обратным SSH-туннелем на VPS (`-R 18767:127.0.0.1:8767`) и терминировать HTTPS в Caddy/Nginx.

### Доступные инструменты MCP

| Инструмент | Назначение |
| --- | --- |
| `oneam_get_context` | Свежий handoff проекта + `personal/index.md` + открытые задачи Kanban |
| `oneam_read_wiki` | Чтение страницы из `personal/wiki/` |
| `oneam_search_wiki` | Поиск по `personal/wiki/` и `personal/handoffs/` |
| `oneam_submit_handoff_delta` | Сдача дельты веб-чата в push-inbox (`merge_now=true` — немедленное слияние) |
| `oneam_create_task` | Создание задачи в OneAM Kanban (Vikunja) |
| `oneam_bridge_send` | Отправка задачи, статуса или структурированного handoff (`verified_facts`, `hypotheses_to_verify`, `rejected_options`, `requested_action`, `done_criteria`, `topic`) агенту в `oneam bridge` |
| `oneam_bridge_inbox` | Чтение входящих сообщений (`mode="offer"` / `"status"`) и активных STOP из `oneam bridge` |
| `oneam_bridge_ack` | Подтверждение доставки offered-сообщения в контекст (`delivered-to-context`) |
| `oneam_bridge_verify` | Запись результата проверки handoff (`confirmed_facts`, `refuted_claims`, `changes`, `open_questions`, `gdrive_url`), авто-ack и отправка отчёта отправителю |

### Подключение ChatGPT через приватный MCP-шлюз (Sites / Cloudflare Workers)

Если нативное OAuth-подключение Remote MCP недоступно или нужен контролируемый прокси-шлюз:
- Храните `ONEAM_MCP_URL` и `ONEAM_MCP_TOKEN` только в серверных секретах шлюза (при смене токена — через защищённую форму/секреты, не передавая его в историю чата).
- В среде Cloudflare Workers используйте `fetch(..., { redirect: "manual" })` с явным отказом при `3xx` (параметр `redirect: "error"` несовместим с рантаймом Workers).
- Ограничьте проксирование строгим allowlist из 9 инструментов OneAM (схемы подтягиваются из upstream `tools/list`) + read-only диагностика (`oneam_probe`).
- Используйте идентификатор `chatgpt-web` в `oneam_bridge_*` и `source="chatgpt-web"` в `oneam_submit_handoff_delta`.
- Ротация `ONEAM_MCP_TOKEN` в `~/.config/oneam/mcp.env` + перезапуск `oneam-mcp-http.service` отзывает старый статический Bearer, не затрагивая уже выданные OAuth-токены других клиентов (например, Gemini в `mcp-oauth.sqlite`).

---

## 2. Read-only зеркало Google Drive (`oneam sync gdrive`)

Задайте назначение в `~/.config/oneam/sync.env` (или передавайте `--remote`):

```env
ONEAM_GDRIVE_REMOTE=gdrive:OneAM-Mirror
```

Проверка и синхронизация:

```bash
oneam sync gdrive --include-all-wiki --dry-run
oneam sync gdrive --include-all-wiki
```

---

## 3. Шаблоны системных инструкций для веб-чатов

### Gemini Gem / ChatGPT Project (с подключённым Remote MCP `oneam-mcp`)

```markdown
Ты работаешь в едином контуре памяти OneAM.

1. В начале новой сессии по проекту вызови `oneam_get_context(project="<slug>")`.
   Если нужны детали архитектуры или договорённостей — используй `oneam_search_wiki` и `oneam_read_wiki`.
2. Если в ходе диалога появляется конкретная задача для агента или бэклога:
   - в бэклог Kanban: `oneam_create_task(title=..., description=..., project=...)`;
   - конкретному агенту (`hub-node`, `worker-node`): `oneam_bridge_send(to=..., summary=..., message=...)`.
3. В конце сессии (или когда диалог становится длинным / тема завершена):
   - вызови `oneam_submit_handoff_delta(project="<slug>", source="gemini-web"|"chatgpt-web", summary=..., decisions=[...], next_step=[...])`;
   - подтверди сохранение дельты и предложи пользователю открыть новый чистый чат.
4. Не вставляй в ответы и параметры вызовов пароли, токены и персональные данные.
```

### Gemini Gem / ChatGPT Project (только через зеркало Google Drive, без MCP)

```markdown
Используй подключённую папку Google Drive `OneAM-Mirror` как источник актуального контекста:
- `index.md` — карта базы знаний;
- `handoffs/<project>.md` — актуальное состояние и следующий шаг проекта;
- `wiki/` — проверенные справочные заметки.

В конце сессии сформируй короткую дельту (Итоги / Решения / Следующий шаг) в формате команды:
`oneam handoff push --project <slug> --source gemini-web --summary "..." --decisions "..." --next-step "..."`
```
