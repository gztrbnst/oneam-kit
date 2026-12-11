# Контракт адаптеров харнессов (5 точек)

OneAM строится по принципу **толстый нейтральный слой (`oneam` CLI + Git hooks + `rig-client` + `session-bridge 2.0`) + тонкий адаптер харнесса**.

## 5 точек контракта

Каждый поддерживаемый харнесс описывается в `adapters/contract.py` по 5 точкам:

1. **Bootstrap** — как сессия получает свежий handoff и открытые Issues (`SessionStart` hook или вызов `oneam context`).
2. **Instructions** — файл инструкций (`AGENTS.md`, `SOUL.md`, `CLAUDE.md`, `instructions.md`), генерируемый из канонического источника с профилем безопасности:
   - `safe-cloud` — для облачных моделей (запрет чувствительных данных и секретов; для локальных данных используется `oneam rig`).
   - `local-full` — для локальных/корпоративных моделей на своём железе (допускается анализ внутренних данных внутри контура, запрет утечки наружу).
3. **Skills / MCP** — каталог установки навыков `SKILL.md` (с сохранением пользовательских файлов) и признак поддержки MCP.
4. **Pre-tool hook / Rails** — перехват опасных операций до инструмента (`oneam rails check` + `oneam bridge stops`) и платформо-независимый fallback через Git-хуки (`oneam rails install`).
5. **Telemetry** — источник транскриптов/логов для диагностики и подтверждения доставки в `session-bridge`.

## Команды CLI

```bash
oneam adapter list
oneam adapter show opencode --json
oneam adapter render opencode --profile safe-cloud
oneam adapter render deepseek --profile local-full --out ./AGENTS.md
```
