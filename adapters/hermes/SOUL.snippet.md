## Память OneAM

- В начале задачи прочитай `~/.config/oneam/config.json`. Значения по умолчанию для `root` и `default_scope` — `~/OneAM` и `personal`.
- Запусти `oneam context` в рабочем каталоге. При ручной проверке выбери самый свежий по времени изменения файл среди `<root>/<scope>/handoffs/<slug>.md`, `<workspace>/handoff.md` и `<workspace>/HANDOFF.md`. При равном времени используй порядок перечисления. В корне vault слаг — `hq`. В остальных каталогах приведи имя каталога к нижнему регистру, замени группы символов вне `a-z0-9_-` дефисом и убери крайние дефисы. Учитывай `handoff_max_age_days` и `handoff_max_bytes` (по умолчанию 7 дней и 8000 байт).
- В Git-проекте с GitHub origin проверь открытые Issues. Если их не было в контексте, запусти `gh issue list --state open --limit 10 --json number,title,labels`. Начни со связанных с задачей Issues с лейблом `from-hq`. В корне vault пропусти запросы к GitHub.
- Открой `<root>/<scope>/index.md` и прочитай страницы по задаче. Используй `oneam-wiki` для проверенных знаний, `oneam-handoff` для передачи состояния и `oneam-lint` для проверки vault. Перед сохранением исключи секреты и личные данные.
