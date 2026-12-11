# Архитектура OneAM Kit

**OneAM (One Assistant Memory)** — это открытый набор инструментов, контрактов и практик для работы с несколькими AI-агентами (Antigravity, Claude Code, Codex, Hermes, OpenCode, локальные LLM) над одними и теми же проектами без потери контекста, без привязки к одному харнессу и без утечек секретов или персональных данных.

---

## 1. Ключевой принцип: толстый нейтральный слой + тонкие адаптеры

Большинство агентных систем привязывают память, хуки безопасности и координацию к конкретному инструменту (только Claude Code, только Cursor, только Codex). При смене инструмента или параллельной работе в двух харнессах инфраструктура разваливается.

OneAM разделяет систему на два уровня:
- **Толстый нейтральный слой** (`bin/oneam`, `adapters/handoff.py`, `rails/`, `bridge/`, `kanban/`, `rig_client/`, `skills/`) — написан на стандартной библиотеке Python 3, не зависит от харнесса и работает одинаково на Linux, macOS и Windows.
- **Тонкие адаптеры харнессов** (`adapters/<harness>/`) — отвечают только за подключение `SessionStart`-хука, симлинков на скиллы и генерацию инструкций (`AGENTS.md` / `SOUL.md`) по единому контракту ([docs/harness-contract.md](docs/harness-contract.md)).

```mermaid
flowchart TB
    subgraph Harnesses["Тонкие адаптеры харнессов"]
        AGY["Antigravity"]
        CC["Claude Code"]
        CDX["Codex"]
        HRM["Hermes"]
        OC["OpenCode"]
        LOC["Локальные LLM"]
    end

    subgraph Core["Толстый нейтральный слой (oneam CLI)"]
        CTX["oneam context / go / doctor\nHandoff + Wiki + SessionStart"]
        RAILS["oneam rails\nGit-хуки: секреты, EOL/BOM, упоминания ИИ"]
        BRIDGE["oneam bridge\nSQLite-шина между сессиями (TTL, STOP)"]
        KANBAN["oneam kanban\nАдаптер Vikunja + фильтр утечек + Webhook"]
        RIG["oneam rig\nКлиент локальных OpenAI-совместимых LLM"]
    end

    subgraph Storage["Хранилища и внешние системы"]
        VAULT["Markdown Vault\n(personal / work, Syncthing)"]
        SQLITE["SQLite\nsession-bridge.sqlite"]
        GH["GitHub Issues\n(лейбл from-hq)"]
        VK["Vikunja Kanban\n(REST API + Webhooks)"]
        LLM["Локальный LLM-сервер\n(OpenAI-compatible /v1)"]
    end

    AGY & CC & CDX & HRM & OC & LOC --> CTX
    AGY & CC & CDX & HRM & OC --> RAILS
    AGY & CC & CDX & HRM & OC --> BRIDGE
    AGY & CC & CDX & HRM & OC --> KANBAN
    AGY & CC & CDX & HRM & OC & LOC --> RIG

    CTX --> VAULT
    CTX --> GH
    CTX --> BRIDGE
    CTX --> KANBAN
    BRIDGE --> SQLITE
    KANBAN --> VK
    KANBAN --> BRIDGE
    RIG --> LLM
```

---

## 2. Модель памяти: 3 слоя вместо «бесконечного чата»

Хранить всю историю в одном длинном чате дорого и ненадёжно — контекст деградирует. OneAM делит память на три явных слоя в локальном Markdown Vault (`~/OneAM`):

1. **LLM-Wiki (`<scope>/wiki/*.md` + `index.md`)** — *долгосрочные проверенные знания*.
   - Каждая страница обязана иметь YAML-шапку (`verified: YYYY-MM-DD`, `scope`, `tags`) и быть достижима по ссылкам из `index.md`.
   - Обновляется через навык `oneam-wiki` только после живой проверки фактов.
2. **Буфер Handoff (`<scope>/handoffs/<project>.md`)** — *оперативное состояние между сессиями*.
   - Жёсткие лимиты по умолчанию: **≤ 8000 байт UTF-8** и **свежесть ≤ 7 дней**.
   - Фиксирует ветку/коммит, текущее состояние, незавершённые шаги, жёсткие ограничения и *один* конкретный следующий шаг.
   - Прежняя версия при обновлении через `oneam-handoff` архивируется в `archive/handoffs/`.
3. **Линтер памяти (`oneam-lint`) и диагностика (`oneam doctor`)** — *гигиена знаний*.
   - `oneam-lint` (`lint_vault.py`) проверяет битые ссылки, «сиротские» страницы без пути от `index.md`, устаревшие страницы (`--stale-days 30`), конфликты Syncthing и случайные секреты.
   - `oneam doctor` проверяет конфиг, установленные навыки, наличие `index.md` и свежесть/размер `handoff`.

Vault делится на изолированные области (`personal/` и `work/`), при этом **личный vault никогда не пушится в публичные или проектные Git-репозитории**.

---

## 3. Модель событий и координации

Агенты работают дискретными сессиями и часто на разных машинах (например, ноутбук + рабочая станция). Модель событий OneAM связывает асинхронные внешние события со стартом следующей сессии агента:

```mermaid
sequenceDiagram
    participant Human as Человек / Внешняя система
    participant Vikunja as Vikunja Kanban
    participant Webhook as oneam kanban webhook-serve
    participant Bridge as oneam bridge (SQLite)
    participant Hook as SessionStart Hook
    participant Agent as AI-агент (любой харнесс)

    Human->>Vikunja: Комментарий / снятие needs-human / тег [agent:dev]
    Vikunja->>Webhook: POST /webhook (HMAC X-Vikunja-Signature)
    Webhook->>Bridge: Enqueue (идемпотентность по event+task+comment)
    Note over Bridge: BEGIN IMMEDIATE, TTL, ревизии, sticky STOP

    Human->>Agent: Открывает новую сессию в проекте
    Agent->>Hook: Триггер SessionStart
    Hook->>Hook: Читает свежий handoff (<project>.md)
    Hook->>Bridge: Read-only peek входящих сообщений + STOP-барьеров
    Hook->>Vikunja: Read-only срез открытых задач (таймаут 2 с)
    Hook-->>Agent: Инъекция единого контекста на старте
    Agent->>Bridge: offer / ack после обработки
```

### Гарантии шины `oneam bridge` (session-bridge 2.0)
- **Транзакционность:** SQLite с `BEGIN IMMEDIATE` и `secure_delete=ON`.
- **Идемпотентность:** повторная доставка вебхука или сообщения с тем же ключом не создаёт дублей.
- **Ревизии и TTL:** устаревшие поручения не выполняются поверх свежих.
- **Sticky `STOP`-барьеры:** экстренная остановка работы агента (`oneam bridge send --kind stop`), которая видна на каждом `SessionStart` и в `oneam bridge stops --to <id>`, пока отправитель явно не снимет её через `oneam bridge cancel`.
- **Маршрутизация:** тег `[agent:<agent_id>]` в задаче или комментарии направляет событие конкретному агенту (например, на нужную машину).

---

## 4. Границы безопасности и профили доступа

OneAM разделяет среды выполнения на два явных профиля ([adapters/contract.py](adapters/contract.py)):

| Профиль | Где используется | Правила |
| :--- | :--- | :--- |
| **`safe-cloud`** | Облачные модели (Antigravity, Claude Code, Codex, OpenCode) | Запрещена передача чувствительных данных и секретов. Для работы с такими данными используется делегирование в локальную LLM (`oneam rig`). |
| **`local-full`** | Локальные LLM-эндпоинты | Полный доступ к локальным данным без отправки наружу. |

### Три рубежа защиты
1. **Git-рельсы (`oneam rails`)** — единые `pre-commit`, `commit-msg`, `pre-push` хуки для всех харнессов и ручного Git:
   - блокируют коммит `.env`, ключей и токенов;
   - нормализуют и защищают EOL/BOM (`.sh` → LF без BOM, `.bat`/`.cmd` → CRLF, `.ps1` → сохранение исходного формата);
   - опционально блокируют утечку упоминаний ИИ в коммитах и diff;
   - на Windows обходят заглушку `python3` из Microsoft Store через fallback `ONEAM_PYTHON → python3 → python → py -3 → oneam`.
2. **Фильтр утечек канбана (`kanban/pii.py`)** — любая запись в Vikunja проверяется локально до отправки по сети (код возврата `2` при срабатывании). Блокируются контакты, личные и платёжные реквизиты, секреты и токены; разрешаются короткие ссылки на задачи (`jira PROJ-123`, `ticket #12345`, `issue #42`).
3. **Изоляция секретов в клиенте LLM (`rig_client/`)** — ошибки возвращаются с безопасной категорией (`http_error`, `timeout`, `connection_error`, `length_truncated`) без утечки ключей и `Authorization`-заголовков.

---

## 5. Карта модулей репозитория

| Каталог / файл | Назначение |
| :--- | :--- |
| `bin/oneam` | Единый CLI (`context`, `doctor`, `go`, `rails`, `bridge`, `kanban`, `rig`, `adapter`) |
| `bin/hq-snapshot`, `bin/oneam-sync-labels` | Сводка штаба по проектам и синхронизация лейблов GitHub Issues |
| `adapters/` | Контракт харнессов (`contract.py`), резолвер контекста (`handoff.py`) и адаптеры для Antigravity, Claude Code, Codex, Hermes, OpenCode |
| `skills/memory/` | Навыки памяти: `oneam-handoff`, `oneam-wiki`, `oneam-lint` |
| `skills/kit/` | Инженерные навыки: `delegate-router`, `review-diff`, `verify-before-done` |
| `skills/hq/` | Координация штаба: `hq-triage` |
| `rails/` | Платформо-независимые проверки секретов, EOL/BOM, упоминаний ИИ и Git-хуки |
| `bridge/` | SQLite-шина межсессионного взаимодействия (`session-bridge 2.0`) |
| `kanban/` | Клиент Vikunja, фильтр утечек, генератор отчётов и HTTP-приёмник вебхуков |
| `rig_client/` | Клиент OpenAI-совместимых локальных LLM-серверов (+ PowerShell-обёртка) |
| `template/` | Шаблон нового Markdown Vault |
| `tests/` | Автотесты на стандартном `unittest` (без внешних зависимостей) |
