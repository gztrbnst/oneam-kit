# Передача задач из штаба OneAM

Для Git-проектов в `~/projects/*` с GitHub remote используй GitHub Issues. Проверь открытые задачи на дубли и создай тикет с `from-hq` и одним типом из `bug`, `feature`, `proposal`, `docs`, `security`. Все шесть лейблов можно подготовить командой `oneam-sync-labels --repo <owner/repo>`. Флаг `--dry-run` покажет команды.

```sh
gh issue list --repo <owner/repo> --state open --limit 20 --json number,title,labels
gh api repos/<owner>/<repo>/issues/<N>
gh issue create --repo <owner/repo> --title ... --label from-hq --label <type> --body ...
```

Для деталей используй `gh api`, чтобы обойти ошибку `gh issue view` с устаревшим полем `projectCards`. Добавь `Closes #N` в PR или коммит, который завершает задачу.

```markdown
### Контекст
Краткая постановка и ссылка oneam-bridge:<id>, если задача пришла через мост.

### Что сделать
Конкретное изменение.

### Критерий готовности
Проверка, по которой можно принять результат.
```

Для контуров без Git из `handoff_contours` в `~/.config/oneam/config.json` используй локальный `handoff.md` по правилам контура. Под заголовком `## Следующий шаг` укажи ближайшее действие.

На `SessionStart` Antigravity и Claude Code загружают свежий handoff и открытые Issues из GitHub origin, выводя `from-hq` первыми. Codex проверяет Issues по инструкции в `AGENTS.md`. В самом vault запросы к GitHub пропускаются. Для корня vault используется слаг `hq` и файл `<oneam_root>/<scope>/handoffs/hq.md`. Для репозитория `oneam` используется `handoffs/oneam.md`.

Одна сессия — один итоговый handoff. Оставь в нём текущее состояние, ссылку на задачу и следующий шаг. Исключи секреты и личные данные из передаваемых материалов.
