# Адаптер OpenCode

Установка навыков OneAM и CLI `oneam`:

```bash
./install.sh --target opencode --all --rails
```

- Навыки устанавливаются симлинками в `~/.config/opencode/skills/` с сохранением существующих пользовательских навыков (`preserve_existing=True`).
- Сгенерировать файл инструкций из канонического контракта с профилем `safe-cloud` (для облачных моделей) или `local-full` (для локальных моделей):

```bash
oneam adapter render opencode --profile safe-cloud --out ~/.config/opencode/AGENTS.md
# или для локальной модели:
oneam adapter render opencode --profile local-full --out ./AGENTS.md
```

- Запуск в проекте через единый лаунчер:

```bash
oneam go opencode <project>
```
