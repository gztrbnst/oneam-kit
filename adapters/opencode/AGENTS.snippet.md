## Память OneAM (OpenCode)

- В начале задачи прочитай `~/.config/oneam/config.json` (по умолчанию `root=~/OneAM`, `default_scope=personal`) и выполни `oneam context` в рабочем каталоге.
- В Git-проекте с GitHub origin проверь открытые Issues (`gh issue list --state open --limit 10 --json number,title,labels`); в корне vault запросы к GitHub пропускай.
- Открой `<root>/<scope>/index.md` и читай только относящиеся к задаче страницы. Используй `oneam-wiki`, `oneam-handoff`, `oneam-lint`, `oneam rails check` и `oneam bridge`.
- Для полной профильной инструкции (`safe-cloud` / `local-full`) используй `oneam adapter render opencode --profile <profile>`.
