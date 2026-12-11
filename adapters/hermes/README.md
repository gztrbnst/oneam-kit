# OneAM в Hermes

Из корня OneAM выполни:

```sh
./install.sh --all --target hermes
```

Установщик подключает выбранные навыки в `~/.hermes/skills`. Для установки в отдельный профиль укажи его имя.

```sh
./install.sh --all --target hermes --hermes-profile <name>
```

Для профиля `<name>` навыки подключаются в `~/.hermes/profiles/<name>/skills`. Добавь содержимое фрагмента OneAM в `~/.hermes/profiles/<name>/SOUL.md`. Для стандартного профиля можно добавить правила в `AGENTS.md` проекта. [Фрагмент для SOUL.md](SOUL.snippet.md), [фрагмент для AGENTS.md](../codex/AGENTS.snippet.md).

Чтобы `oneam go hermes` выбирал этот профиль автоматически, добавь поле `"hermes_profile": "<name>"` в объект `~/.config/oneam/config.json`. Команда `oneam doctor` проверит все семь навыков OneAM и наличие `SOUL.md` в указанном профиле.

Запусти `oneam go hermes` в каталоге проекта или передай путь. Флаг `--profile` переопределяет профиль из конфигурации, `--profile default` выбирает стандартный профиль, а `--model` задаёт модель для сессии. Каталог можно также передать напрямую через `hermes --in <project>`. [Документация Hermes](https://hermes-agent.nousresearch.com/docs/reference/cli-commands).

```sh
oneam go hermes <project> --profile <profile> --model <model>
```
