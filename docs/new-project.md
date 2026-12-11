# Разворачивание нового проекта

Короткий 5-шаговый чеклист для нового Git-проекта в `~/projects/<name>`, совместимого со штабом OneAM и `hq-snapshot`.

## 1. Создать репозиторий
Создай локальный каталог и приватный (или публичный) репозиторий на GitHub:

```sh
mkdir -p ~/projects/<name> && cd ~/projects/<name>
git init -b main
gh repo create <owner>/<name> --private --source=. --remote=origin
```

## 2. Синхронизировать 6 стандартных лейблов
Залей лейблы `from-hq`, `bug`, `feature`, `proposal`, `docs`, `security` через `oneam-sync-labels`:

```sh
oneam-sync-labels --repo <owner>/<name> --dry-run
oneam-sync-labels --repo <owner>/<name>
```

Если утилита не в `PATH`, запусти `bin/oneam-sync-labels` из репозитория OneAM (или установи её через `./install.sh --hq`).

## 3. Заполнить `AGENTS.md`
Скопируй 5-блочный шаблон [`docs/templates/AGENTS.md`](templates/AGENTS.md) в корень нового репозитория и замени плейсхолдеры `<...>`:

```sh
cp <path-to-oneam>/docs/templates/AGENTS.md ./AGENTS.md
```

Держи файл компактным: назначение и границы, источники правды, проверки перед коммитом, жёсткие ограничения, процесс разработки.

## 4. Добавить базовый `.gitignore`, `README.md` и `tests/`
Исключи секреты, окружения, кэши и тяжёлые локальные артефакты. Минимальный каркас:

```sh
mkdir -p tests
cat <<'EOF' > .gitignore
.env
.env.*
__pycache__/
*.pyc
.pytest_cache/
.venv/
venv/
*.log
*.tmp
EOF
```

Добавь хотя бы один smoke-тест в `tests/` и зафиксируй команду запуска в `AGENTS.md`.

## 5. Проверить видимость в `hq-snapshot`
Сделай первый коммит, запушь `main` и убедись, что проект появился в сводке штаба:

```sh
git add AGENTS.md .gitignore README.md tests/
git commit -m "Initialize project scaffold"
git push -u origin main
hq-snapshot --log-lines 0
```

После этого проект автоматически подхватывает открытые GitHub Issues на `SessionStart` и виден в `hq-snapshot`.
