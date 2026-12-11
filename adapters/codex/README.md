# OneAM в Codex

Из корня OneAM выполни:

```sh
./install.sh --all --target codex
```

Установщик создаёт ссылки на выбранные навыки в `~/.codex/skills` и на хук в `~/.codex/oneam/session_handoff.py`. Для установки только навыков памяти используй `--memory`.

Добавь фрагмент в `AGENTS.md` проекта или в `~/.codex/AGENTS.md` для всех проектов. [Фрагмент инструкций](AGENTS.snippet.md).

Добавь запись `SessionStart` из сниппета в `~/.codex/hooks.json`, сохранив другие хуки. Подтверди доверие к хуку через `/hooks` в Codex. При старте он добавит свежий handoff и доступные GitHub Issues. [Сниппет](hooks.snippet.json) · [Документация Codex](https://learn.chatgpt.com/docs/hooks).

Из каталога проекта можно запустить `oneam go codex` или посмотреть контекст через `oneam context`.
