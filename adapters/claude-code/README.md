# OneAM в Claude Code

Из корня OneAM выполни:

```sh
./install.sh --all --target claude
```

Установщик создаёт ссылки на навыки в `~/.claude/skills` и на хук в `~/.claude/oneam/session_handoff.py`. Для установки только навыков памяти используй `--memory`.

Добавь содержимое [hooks.snippet.json](hooks.snippet.json) в `~/.claude/settings.json`. Если уже есть `hooks.SessionStart`, добавь запись из примера в этот массив, сохранив существующие записи. Путь команды использует `$HOME` и ссылку, созданную установщиком. Оставь checkout OneAM на месте, пока пользуешься ссылками.

Проверь команду из каталога проекта и открой новую сессию Claude Code.

```sh
printf '{}\n' | python3 "$HOME/.claude/oneam/session_handoff.py"
```

Хук берёт рабочий каталог из `cwd` события или из собственного текущего каталога. Свежий handoff вместе с путём к индексу появляется в `additionalContext`. Без свежего handoff команда возвращает `{}`.

Схема события и ответа описана в [справке Claude Code по хукам](https://code.claude.com/docs/en/hooks).
