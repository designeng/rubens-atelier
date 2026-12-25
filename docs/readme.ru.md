# rubens-atelier

[English](../README.md) · **Русский**

Software factory в духе мастерской Рубенса: агенты-кодеры работают подмастерьями (план, реализация, CI, PR), а мастер — человек — ревьюит и ставит подпись мержем. Работает и с GitHub issues, и для разработки с нуля.

HTTP-сервис для запуска агентов-кодеров как долгих фоновых задач: FastAPI, Celery и Redis. Агента выбирает id модели: по умолчанию Claude Code ([Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk)), Claude Code через OpenRouter или Codex CLI (см. [Провайдеры](#провайдеры)).

Главный сценарий: агент берёт issue из GitHub, реализует его, прогоняет проверки, пушит ветку и открывает PR.

<p align="center"><img src="architecture.ru.svg" alt="Поток задачи: клиент → Redis → Celery worker → агент-кодер" width="100%"></p>

## Запуск

```bash
cp .env.example .env          # ANTHROPIC_API_KEY (или ключ другого провайдера), HARNESS_API_TOKEN, HARNESS_GITHUB_TOKEN
docker compose up -d --build  # redis, postgres, migrate (разовый), api :8000, worker, beat
```

Доска: http://localhost:8000/board (если сервер задаёт `HARNESS_API_TOKEN`, доска попросит его ввести; потом он в меню ⋯ → API token).

Без `HARNESS_API_TOKEN` API принимает только запросы с этой машины: клиент с loopback-адреса, loopback в `Host` (защита от DNS rebinding) и без `Origin` чужого сайта. Для `make dev` этого достаточно. В compose запросы с хоста приходят в контейнер с адреса Docker-шлюза, поэтому там токен нужен. За reverse proxy на той же машине прокси должен передавать `X-Forwarded-For`, иначе задайте токен. Redis и Postgres в compose опубликованы только на `127.0.0.1`.

Агенту в контейнере нужен ключ его провайдера. Для Claude Code (по умолчанию) это `ANTHROPIC_API_KEY` или вместо него `CLAUDE_CODE_OAUTH_TOKEN`, который выдаёт `claude setup-token`; логин из keychain хоста в контейнер не попадает. OpenRouter нужен `HARNESS_OPENROUTER_API_KEY`, Codex — `HARNESS_CODEX_API_KEY` (см. [Провайдеры](#провайдеры)).

Kubernetes: Helm-чарт в `deploy/helm/rubens-atelier`, см. [kubernetes.ru.md](kubernetes.ru.md).

Локально без Docker, со своими Redis и Postgres:

```bash
uv sync
uv run python -m app.migrate                                    # схема актуальна до старта сервисов
uv run uvicorn app.api:app --reload
uv run celery -A app.celery_app worker -l info --pool threads   # на macOS prefork+spawn не работает
uv run celery -A app.celery_app beat -l info
uv run pytest
uv run ruff check . && uv run pyright                           # или: make lint
```

CI (`.github/workflows/ci.yml`) на каждом pull request и при push в `main` запускает pytest, ruff, pyright, `make web-test`, сборку Docker-образа (без push) и рендер Helm-чарта. Тег `v*` (`make release`) публикует образ и чарт в GHCR (`release.yml`).

### Доска (web/)

Доска: приложение на Vue 3 + Vite + TypeScript в `web/`. Нужны Node 22 и pnpm (`corepack enable` подставит версию из `web/package.json`). `vite build` пишет сборку в `app/static/dist/` (в git её нет), `GET /board` отдаёт её оттуда. Без сборки `/board` показывает страницу с просьбой выполнить `make web-build`; API и Python-тестам Node не нужен.

- `make web-build`: установить зависимости и собрать доску. `make dev` делает это сам, если `app/static/dist/` нет; после изменений в `web/` пересоберите или используйте dev-сервер.
- `make web-dev`: dev-сервер Vite с hot reload на http://localhost:5173/board/. Запросы к API идут на http://localhost:8000, поэтому рядом запустите `make api` (или `make dev`).
- `make web-test`: проверка типов (`vue-tsc --noEmit`) и юнит-тесты (Vitest). Внутри `web/`: `pnpm typecheck`, `pnpm test`.

Docker-образ собирает доску сам, в отдельной Node-стадии.

## API

| Метод | Путь | |
|---|---|---|
| `POST` | `/tasks` | Произвольная задача (`prompt`, опционально `repo_url`, `verify_command`, `model`, `effort`, `allowed_tools`, `max_budget_usd`, `lean_context`, …) |
| `POST` | `/issues/run` | `{repo, number, verify_command?, prompt?}`: работа над issue от начала до PR |
| `GET` | `/tasks/{id}` | Статус, результат, стоимость, `session_id`, `pr_url` |
| `GET` | `/tasks/{id}/stream` | SSE: история и живые события до завершения задачи, поддерживает `Last-Event-ID` |
| `GET` | `/tasks/{id}/events?after=` | Те же события страницами |

Над колонками есть поиск по названию или номеру issue и фильтры по причине, сотруднику и срочности; в меню проектов видно, сколько решений ждёт в каждом. Состояния поставляемых workflow там показаны словами (`awaiting_merge` — «PR ready to merge», `needs_human` — «Stuck»); имена состояний из собственного workflow — как есть.

В борде кнопка **Session** (в блоке «Now» истории и у каждого run'а) показывает полную сессию агента: промпт, текст, thinking, вызовы инструментов с результатами, вывод verify и итог. Она читает `/tasks/{id}/stream` и обновляется на лету до конца run'а, а при обрыве соединения переподключается с последнего события. Строки событий обрезаются до 8000 символов. Run'ы фабрики остаются доступны и после того, как Redis их удалил, — из архива в Postgres (см. ниже).
| `POST` | `/tasks/{id}/cancel` | Отмена: задача из очереди снимается сразу, работающая останавливается в течение примерно 2 секунд |
| `GET` | `/tasks?status=` | Список задач |

Наблюдаемость. `GET /healthz` (без токена) проверяет Redis и Postgres, у каждого таймаут 2 секунды: отвечает `200 {"ok": true, "redis": true, "postgres": true}` или `503`, где упавшая зависимость равна `false`. Есть и поле `sandbox`: при старте воркер проверяет bubblewrap и, если он не работает, пишет в лог ошибку с подсказкой; `/healthz` показывает результат как `true`, `false` (с коротким `sandbox_detail`) или `null` (ни один воркер ещё не отчитался; последний отчёт хранится до следующего старта воркера, см. `checked_at`). Это только предупреждение: оно не меняет `ok` и код ответа. `GET /metrics` (bearer-токен) отдаёт текст в формате Prometheus, считается при каждом запросе: `harness_queue_depth` (сообщений в очереди Celery), `harness_tasks{status}` (200 новейших задач в Redis) и, по `runs` в Postgres за последние 24 часа, `harness_runs{status}`, `harness_run_cost_usd_sum`, `harness_run_tokens_sum{kind}` (`input`, `cache_read`, `cache_write`, `output`), `harness_run_failed_tool_calls_sum`, `harness_run_duration_seconds_sum` / `_count` (завершённые run'ы) и `harness_run_success_ratio` (succeeded / (succeeded + failed), 0 если их нет). Это gauge'и за окно, а не счётчики.

Облегчённый контекст. `HARNESS_LEAN_CONTEXT=true` (или `"lean_context": true` в задаче) запускает агента с минимальным контекстом: короткий системный промпт вместо пресета Claude Code, без предзагрузки CLAUDE.md и skills (документацию репозитория агент читает сам, когда она нужна). Sandbox и правила для файлов с секретами остаются как есть. На доске селектор **Context** у story (в разделе **Advanced**: default, full, lean) переопределяет глобальное значение для этой story. В lean-story каждый шаг агента начинает новую сессию, а её контекст передают артефакты; resume роли не используется. Шаг, прерванный лимитом ходов, лимитом подписки или смертью воркера, всё равно продолжает свою сессию. Без lean состояние с `resume` продолжает сессию роли, пока она небольшая: пока её последний запрос прочитал не больше `HARNESS_RESUME_MAX_CONTEXT_TOKENS` токенов (60000; 0 — без ограничения). Каждый запрос перечитывает всю сессию, поэтому сверх порога визит начинает новую сессию по артефактам; прерванная работа (лимит ходов, лимит подписки, смерть воркера) продолжается всегда. Возобновлённая сессия получает короткий промпт только с артефактами, появившимися после предыдущего запуска этой роли: инструкции, задачу и остальное она уже видела.

Любой агент, lean или нет, получает определения только разрешённых инструментов (полностью запрещённые, как Write и Edit у reviewer'а, тоже убираются): остальные встроенные инструменты Claude Code перечитывались бы в каждом запросе, это около 10k токенов. В системном промпте есть и короткие правила для sandbox (файлы через Read/Grep/Edit, одна простая команда на вызов Bash, без `cd` и без изменения переменных окружения): каждая отклонённая команда стоит хода.

Размер контекста (сколько токенов модель прочитала в последнем запросе) виден в прогрессе работающего шага, в заголовке Session и в логе: на старте сессии и при каждом resume. Завершённый run сохраняет свои токены (input без кэша, чтение кэша, запись в кэш, output — суммы по его запросам), контекст последнего запроса и число неудачных вызовов инструментов; доска показывает их под каждым run'ом на вкладке Runs, а `/metrics` суммирует.

Follow-up: `POST /tasks {"prompt": "...", "parent_task_id": "<id>"}` продолжает ту же Claude-сессию в том же workspace. Для issue-задачи он пушит в ту же ветку, и PR обновляется.

```bash
curl -X POST localhost:8000/issues/run -H "Authorization: Bearer $HARNESS_API_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"repo": "acme/app", "number": 42, "verify_command": "make test"}'
```

## Провайдеры

Провайдера определяет id модели, где бы модель ни задавалась: выбор на истории, `model` в состоянии workflow, задача, `HARNESS_DEFAULT_MODEL`. Чтобы модели появились на доске, добавьте их в `HARNESS_MODELS`.

| Id модели | Где работает | Авторизация |
|---|---|---|
| `claude-sonnet-5-5` | Claude Code | `ANTHROPIC_API_KEY` или `CLAUDE_CODE_OAUTH_TOKEN` |
| `openrouter/<slug>`, например `openrouter/anthropic/claude-opus-5` | Claude Code через OpenRouter | `HARNESS_OPENROUTER_API_KEY` |
| `codex/<модель>`, например `codex/gpt-5.5` | Codex CLI (`codex exec`; есть в Docker-образе) | `HARNESS_CODEX_API_KEY` или, вне контейнера, сохранённый `codex login` |

Чем это отличается от Claude:

- **Бюджеты.** Эти прогоны не сообщают стоимость в долларах: Codex отдаёт только токены, а оценка Claude Code ничего не говорит о счёте OpenRouter. Поэтому история или проект с бюджетом откажутся их запускать (вердикт `budget`), а `HARNESS_DEFAULT_MAX_BUDGET_USD` их не ограничивает. Лимит задавайте на ключе OpenRouter или в проекте OpenAI. На доске их расходы не видны.
- **Модели OpenRouter.** Все запросы Claude Code, включая субагентов и фоновые, идут в выбранную модель. Совместимость OpenRouter гарантирует только с моделями самой Anthropic; другие модели могут плохо работать с инструментами Claude Code.
- **Разрешения Codex.** Песочница такая же, как у Claude: запись только в workspace (и `.git`), секретные файлы харнесса и `auth.json` Codex не читаются, в shell агента нет учётных данных. `disallowed_tools: [Write, Edit]` у роли делает весь workspace доступным только для чтения, так что тесты ревьюера тоже не смогут туда писать. Ограничения, которые Codex не умеет соблюдать, приводят к ошибке прогона, а не игнорируются: `HARNESS_BASH_ALLOWED_COMMANDS`, `allowed_tools` и прочие `disallowed_tools`.
- **Лимит шагов Codex.** `max_turns` считает вызовы инструментов, и при превышении прогон останавливается. О команде, заблокированной песочницей, Codex не сообщает, поэтому такие команды не считаются и не показываются; таймаут задачи действует по-прежнему.
- **Документация репозитория.** Codex читает `AGENTS.md`, затем `CLAUDE.md`; облегчённый контекст пропускает оба. Глобальный `~/.codex/AGENTS.md`, если он есть, может всё равно применяться.
- **Лимиты.** Темп планировщика следует только окнам подписки Claude и сдерживает истории всех провайдеров. Лимит Codex завершает прогон ошибкой (`model_error`), а не возвращает его в очередь.

При смене модели истории на другого провайдера сессии начинаются заново, потому что перенести сессию между провайдерами нельзя. Новая сессия получает артефакты целиком.

## Фабрика: проекты, доска, workflow

Поверх задач работает фабрика. **Проект** — это тенант: свой репозиторий и своя `verify_command`. В проекте есть **work items** (epic, story, task), и каждый item идёт по своему **workflow**.

Workflow — это детерминированный конечный автомат в [workflows/](../workflows/). Агент не выбирает следующий шаг. Он возвращает вердикт (enum через structured output), и следующее состояние по этому вердикту определяет `next`. Типы состояний:

| | |
|---|---|
| `agent` | роль из [prompts/](../prompts/)`<role>.md` работает в workspace item'а; есть опции `verify`, `resume` (продолжить свою прошлую сессию), `verdicts`, `disallowed_tools`, `diff` (коммиты и дифф ветки относительно base попадают в промпт, обрезка на 40k символов) |
| `action` | встроенный шаг harness'а, например `open_pr` |
| `check` | внешнее условие, которое проверяется по webhook'ам GitHub и beat'ом, не занимая воркер; сейчас это `ci` |
| `human` | запрос во inbox с вариантами ответа; ответ продвигает item дальше |
| `terminal` | `succeeded`, `failed` или `cancelled` |

`max_visits` и `on_exhausted` защищают от бесконечных циклов, например от пинг-понга implement ⇄ review. Если вердикта нет в `next`, item уходит в `next.error`, а если нет и его, то в `failed`.

Agent-прогон, закончившийся без результата, отдаёт вердиктом причину неудачи: `turn_limit`, `budget`, `model_error`, `verify_failed`, `timeout`, `crashed`, `workspace`, `restart_limit` (см. `FailureReason` в `app/models.py`). В agent-состоянии любую из них можно направить через `next`, остальные, как и раньше, уходят в `next.error`. В `story.yaml` реализатор, у которого кончились ходы, продолжает свою сессию ещё одним заходом в `implement`, это ограничено `max_visits`. Причина сохраняется и в harness-задаче (`failure_reason` в `/tasks/{id}` и в последнем событии `status`).

[workflows/story.yaml](../workflows/story.yaml): `plan` (только чтение, без shell: Read, Grep, Glob) → `implement` (с verify) → `sync_base` → `review` (свежая сессия, без Write/Edit, изменения прямо в промпте) → `publish` (push + PR) → `ci` → `merge` → `awaiting_merge` (человек) → `reflect` (уроки из исправлений истории, см. «Память проекта») → `done`. Если у проекта включён `auto_merge`, шаг `merge` сам вливает проверенный PR с зелёным CI, и story завершается; иначе, или если GitHub отказывает в merge (branch protection, конфликты), PR ждёт человека, а артефакт `merge` объясняет причину. `changes_requested` возвращает item в `implement`, и implementer продолжает свою сессию с замечаниями ревью.

**Защита от дрейфа.** Это обычный код, новых запусков агентов нет. С `scope: true` (planner) ответ содержит список файлов, которые затрагивает план; промпт состояния с `diff` начинается с файлов, расходящихся с планом, а оценивает их reviewer (отключается настройкой проекта `scope_check`, по умолчанию она включена). С `read_only: true` (reviewer) коммит запоминается перед запуском, а после него workspace возвращается к этому коммиту: Bash может писать и без Write/Edit. Следующий сразу за ним `publish` отказывается публиковать другой коммит или незакоммиченные изменения. Публикация вручную обходит и ревью, и эту проверку.

**sync_base** вливает свежую базовую ветку в ветку story. Так параллельные story строятся поверх уже вмёрженной работы друг друга, и их PR не конфликтуют. Используется merge, а не rebase, поэтому проверенная история не переписывается. При конфликте merge остаётся незавершённым, и story переходит в `resolve_conflicts`; артефакт `sync_base` перечисляет конфликтующие файлы. Там implementer разрешает конфликты и коммитит, с лимитом заходов отдельно от `implement`, после чего story снова проходит `sync_base` и ревью. В `awaiting_merge` вариант `update` запускает `sync_base` для открытого PR, когда базовая ветка ушла вперёд или GitHub сообщает о конфликтах. Если у проекта включён `auto_merge`, проверка `merge` делает это сама, когда GitHub сообщает о конфликтах, и story возвращается в In progress; без него PR ждёт, пока человек выберет `update`.

Планировщик пишет артефакт `planner`: подход, файлы, тест-план, риски. Implementer следует этому плану, а ревьюер сверяет с ним результат. Если нужны решения человека (`needs_clarification`), item идёт в `clarify`. Ответ человека возвращает его в `plan`, и планировщик продолжает свою сессию уже с ответом. Если story не помещается в один PR (`too_big`), она уходит в `needs_human` с предложением, как её разбить; оттуда её можно отправить в `replan` с комментарием. План утверждается без человека, а если он нужен, можно сделать отдельный вариант workflow с состоянием `approve_plan`.

**CI-gate.** `check: ci` смотрит GitHub check runs и commit statuses на запушенном head-коммите PR, когда webhook сообщает о завершённой проверке (см. [GitHub webhook](#github-webhook)), и в любом случае раз в `HARNESS_CHECKS_POLL_SECONDS` (`HARNESS_CHECKS_FALLBACK_POLL_SECONDS`, если webhook'и включены). Вердикт выносится, когда завершились все проверки. Если каждая упавшая проверка падает и на голове базовой ветки, это `preexisting`, и item уходит к человеку. Иначе упавшие jobs GitHub Actions перезапускаются, один раз на коммит (отметка — в артефакте `ci_rerun`), и item возвращается в `implement`, только если они упали снова; без права на перезапуск (Actions read/write) он возвращается сразу. Проверка, которая ждёт действия человека (`action_required`), отправляет item к человеку. Артефакт `ci` содержит имена упавших проверок, ссылки и хвост лога GitHub Actions. После фикса PR обновляется тем же push'ем. Если за `grace_seconds` не появилось ни одной проверки, это `no_checks`: в story такой item ждёт, пока его вольёт человек, даже при включённом `auto_merge`, если у проекта не включён `merge_without_ci`. Если за `timeout_seconds`, включая перезапуск, нет результата, item уходит к человеку.

Шаги передают друг другу **артефакты**: итог implementer'а, ревью, комментарии человека, ошибки. Каждый следующий промпт получает последнюю версию каждого артефакта, кроме `harness_issues`: это проблемы окружения, о которых агент сообщает в ответе (нет инструмента или файла, отклонён токен); они остаются на доске для человека. Промпт каждого агента также называет лимиты его запуска (ходы и, для моделей с известной ценой, деньги) и что будет, когда они кончатся. Workspace (clone и ветка `agent/<kind>-<id>`) общий для всех шагов item'а. В репозиторий без единого коммита harness сначала пушит пустой `Initial commit` в базовую ветку, так что проект можно начать со свежесозданного репозитория. Когда item приходит в терминальное состояние `succeeded` (PR смержен), движок ставит в очередь `harness.cleanup_workspace`, и worker удаляет workspace. У упавших и отменённых item'ов он сохраняется: при reopen используется снова.

| Метод | Путь | |
|---|---|---|
| `POST` | `/projects` | `{slug, repo, base_branch?, verify_command?, auto_merge?, merge_without_ci?, scope_check?, budget_usd?}`. С токеном сервера репозиторий проверяется на GitHub: 422, если GitHub отвечает, что токен не может им пользоваться; если GitHub не отвечает, проект создаётся, а `warning` говорит, что проверки не было. На доске `slug` называется **Short name**, `verify_command` — **Test command** |
| `PATCH` | `/projects/{slug}` | `{base_branch?, verify_command?, auto_merge?, merge_without_ci?, scope_check?, budget_usd?}`; `null` очищает значение; `slug`, `repo` и `installation_id` менять нельзя |
| `POST` | `/projects/{slug}/items` | `{title, body, kind?, workflow?, parent_id?, issue?, budget_usd?, priority?, blocked_by?, start?, auto_start?}`. `priority` (-100..100, по умолчанию 0) — срочность из диалога «New story» (Low -10, Normal 0, High 10, Urgent 50): среди шагов, ждущих слот, больший идёт первым; работающих агентов не вытесняет, лимиты проекта действуют. `blocked_by` — до 20 элементов того же проекта, которые должны успешно завершиться до старта этого (иначе `start` отвечает 409 с их именами; упавший или отменённый блокер продолжает блокировать, пока его не переоткроют и он не завершится успешно, или пока его не уберут из списка; цикл — 422). Зависимый элемент с `auto_start` стартует сам, как только все блокеры завершились успешно (сразу, если уже завершились); остальные остаются в backlog, и борд помечает их `ready` (бейдж READY) |
| `POST` | `/projects/{slug}/plan` | `{epic?: {title, body?, priority?, model?, lean_context?, budget_usd?}, items: [{key, …поля выше}]}` создаёт эпик и до 100 элементов разом, всё или ничего. `blocked_by` элемента ссылается на элементы плана по `key` или на существующие по id; элементы без `parent_id` попадают в эпик. Цикл или неизвестная ссылка — 422, `start` у элемента с незавершёнными блокерами — 409. Ответ `{epic, items: {key: item}}` |
| `POST` | `/projects/{slug}/import-issues` | Кладёт открытые GitHub issues репозитория (без PR, до 1000) в backlog историями, привязанными к своему issue, так что PR его закроет; ничего не запускается. Issue, у которого уже есть элемент в любом состоянии, пропускается. Issue автора, который не OWNER, MEMBER или COLLABORATOR репозитория (или с неизвестной ролью), импортируется с пометкой `external`: его текст недоверенный, на доске виден бейдж «External author», а запуск отвечает 409, пока не подтверждён через `?confirm_external=true` (доска спрашивает в диалоге). Истории, импортированные до появления пометки, не помечаются. Возвращает `{imported, skipped}`; его вызывает кнопка «Import issues» на доске |
| `GET` | `/projects/{slug}/board` | Колонки backlog, working, needs_human, done, failed. В done лежат `done_limit` последних по `updated_at` элементов (параметр запроса, по умолчанию 50, максимум 500); общее число приходит в заголовке `X-Done-Total`, а число предложенных агентами заметок, ждущих проверки, — в `X-Proposed-Notes` |
| `GET` | `/projects/{slug}/inbox` | Открытые запросы к человеку |
| `GET` | `/items/{id}` | Item, история переходов, запуски, артефакты, открытый запрос |
| `PATCH` | `/items/{id}` | `{title?, body?, priority?, model?, budget_usd?, blocked_by?, auto_start?}`, также в борде (**Edit**; модель — через выбор **Model**, он сохраняет сразу). Шаг, ждущий слот, стартует уже с изменениями, работающий подхватит их со следующего agent-шага; новый priority сразу переставляет его в очереди |
| `GET` | `/models` | Модели для выбора в борде (`HARNESS_MODELS`) и `HARNESS_DEFAULT_MODEL`; ещё `lean_context` по умолчанию и включён ли терминал (`terminal`) |
| `POST` | `/items/{id}/start`, `/items/{id}/cancel` | |
| `POST` | `/items/{id}/exec` + `GET /items/{id}/exec/{exec_id}` | Выполнить shell-команду в рабочей копии задачи (терминал доски; в панели истории есть блок Terminal, если у неё есть ветка). По умолчанию выключено: нужны `HARNESS_TERMINAL_ENABLED=true` и `HARNESS_API_TOKEN`; отказ, пока там работает агент; выполняется на воркере без `HARNESS_*` в окружении, убивается через `HARNESS_TERMINAL_TIMEOUT_SECONDS` |
| `GET` | `/workspaces?size=&phase=&project=` | Все рабочие копии на томе: чья задача или история, размер, `phase` (`orphan`, `finished`, `failed`, `idle`, `busy`) и можно ли удалить (`removable`). `size=false` не считает размер на диске |
| `DELETE` | `/workspaces/{id}` | Удалить одну рабочую копию (id истории или задачи). 409, пока ей пользуется агент, действие или команда терминала или в ней должен продолжить человек; у упавшей истории пропадут непушнутые коммиты. Удаляет воркер (том API read-only), поэтому результат виден в повторном списке |
| `POST` | `/workspaces/prune` | `{older_than_hours?, include_failed?, dry_run?}`: удалить копии завершённых и удалённых историй и задач; `include_failed` добавляет упавшие, отменённые и из бэклога. `HARNESS_WORKSPACE_TTL_HOURS` делает первую часть раз в час автоматически |
| `POST` | `/items/{id}/open-pr` | Запушить ветку и открыть (или обновить) PR сразу, минуя review и CI; работающий агент отменяется (кнопка «Open PR» в панели истории, с подтверждением) |
| `POST` | `/requests/{id}/answer` | `{option, comment?}`; комментарий становится артефактом для следующего агента. Для `answered` и `rework` он обязателен (без него 409). `merged` проверяется на GitHub: 409, пока PR там не влит, 502, если GitHub не удалось спросить |
| `GET` | `/scheduler` | Занятые слоты, очередь, ёмкость и её причина, состояние окон подписки |
| `POST` | `/scheduler/pause`, `/scheduler/resume` | Остановить или возобновить выдачу новых agent-шагов; уже работающие доработают |
| `PATCH` | `/scheduler/limits` | `{max_agents?, max_agents_per_project?, force?}`: поменять лимиты слотов без перезапуска; `DELETE` возвращает значения из настроек |
| `POST` | `/github/webhook` | события GitHub (подписаны `HARNESS_GITHUB_WEBHOOK_SECRET`, а не bearer-токеном): перепроверить item'ы, ждущие этот коммит или PR, см. [GitHub webhook](#github-webhook) |


Кнопка **Workspaces** на доске показывает список и запускает очистку, сначала с предпросмотром.

Настройки проекта можно менять и на доске (**Settings**). Новая `verify_command` действует со следующего agent-шага каждой story, в том числе уже запущенной. Новая `base_branch` действует только на story, у которых ещё нет workspace; уже начатые сохраняют свою базу.

**Память проекта.** Артефакты переносят знание между шагами одной истории, заметки — между историями. Заметка — урок для агентов проекта: конвенция, подводный камень, подход, который не сработал, особенность CI. У каждого проекта своя память (у проектов разные языки и требования). Активные заметки попадают в промпт каждой новой сессии агента, новые первыми, до 8000 символов; возобновлённая сессия их уже видела. Агенты со структурированным ответом (planner, reviewer, reflector) могут предложить до 3 заметок за ответ; они остаются `proposed` и не попадают в промпты, пока человек их не утвердит, потому что текст истории может прийти извне. Заголовок, который в проекте уже есть, повторно не предлагается. Влитая история, которую по дороге поправляли (вернул ревьюер или CI, или человек: комментарий, ответ на уточнение, retry, replan или rework), перед `done` проходит шаг `reflect`: исправления и сказанное при них попадают в артефакт `reflect`, и reflector (Haiku, без shell и записи) предлагает уроки, основанные на них. История, прошедшая без исправлений или возвращённая только из-за merge-конфликта, сразу становится `done`, без запуска агента. Рефлексия не может провалить историю: что бы ни случилось, она заканчивается в `done`. Фрагмент памяти одного проекта (выбранные заметки и/или все с тегом) можно скопировать в другой; копия помнит источник, поэтому повторное копирование пропускает уже перенесённое. Чтобы перенести память на другую фабрику или хранить её в git, активные заметки экспортируются в JSON-файл (`rubens-notes/1`) и импортируются в другом месте; импортированные заметки приходят как `proposed`, потому что файл мог прийти откуда угодно, и обрезаются и нормализуются по тегам так же, как предложения агентов (не больше 500 заметок в файле). Повторный импорт пропускает уже загруженное по той же логике источника. Markdown-экспорт — для чтения. На доске: меню проекта → **Project memory…**; когда есть предложенные заметки, в шапке появляется чип.

| Метод | Путь | |
|---|---|---|
| `GET` | `/projects/{slug}/notes?status=&tag=` | Заметки, новые сверху; `status` — `proposed`, `active` или `archived` |
| `POST` | `/projects/{slug}/notes` | `{title, content, tags?}`: заметка от человека, сразу активна |
| `PATCH` | `/notes/{id}` | `{title?, content?, tags?, status?}`: `status: active` утверждает предложенную, `archived` убирает в архив |
| `DELETE` | `/notes/{id}` | Отклонить предложенную или удалить насовсем |
| `POST` | `/projects/{slug}/notes/copy` | `{from_project, note_ids?, tags?}`: скопировать эти активные заметки сюда активными; возвращает `{copied, skipped}` |
| `GET` | `/projects/{slug}/notes/export?note_ids=&tags=&format=` | Активные заметки файлом: перечисленные плюс заметки с тегом, или все; `format` — `json` (`{format: "rubens-notes/1", project, exported_at, notes: [{id, title, content, tags}]}`) или `markdown` |
| `POST` | `/projects/{slug}/notes/import` | Экспортированный JSON-файл: добавляет заметки как `proposed`; возвращает `{copied, skipped}` |

**Бюджеты.** У проекта и у любого элемента может быть `budget_usd` (больше нуля; `null` снимает лимит). Потрачено — сумма `cost_usd` запусков: элемента и всех его потомков (бюджет epic покрывает его stories) или всех запусков проекта. Элементы, доска и `GET /projects` отдают это как `spent_usd`; доска показывает сумму на карточках, в панели элемента и в шапке. Перед стартом agent-запуска берётся самый жёсткий лимит среди элемента, его родителей и проекта. Если денег не осталось, агент не стартует: шаг завершается вердиктом `budget` и артефактом `error` (в `story.yaml` это уходит в `next.error`, то есть в `needs_human`); поднимите лимит (`PATCH`, поле **Budget** элемента или **Settings**) и повторите. Иначе собственный `max_budget_usd` запуска равен `min(остаток, HARNESS_DEFAULT_MAX_BUDGET_USD)`. Лимит проверяется на старте запуска, поэтому параллельные агенты могут превысить его на величину своих лимитов на запуск.

**Scheduler.** Agent-шаги не уходят в Celery сразу, а ждут в очереди с приоритетом: сначала больший `priority` item'а, при равном — FIFO. Выдаются, только если есть слот: всего не больше `HARNESS_MAX_AGENTS`, на один проект не больше `HARNESS_MAX_AGENTS_PER_PROJECT`. Оба лимита можно менять на лету: в шапке борда (**slots**, **per project**) или через `PATCH /scheduler/limits`; переопределение хранится в Redis и действует для всех диспетчеров. Поднятый лимит сразу выдаёт ждущие шаги; агенты сверх сниженного доделывают свой шаг. Темп задают окна подписки, о которых Claude Code сообщает `rate_limit`-событиями (статус, загрузка, время сброса):
- `rejected` или загрузка ≥ `HARNESS_QUOTA_PAUSE_AT` → новых шагов нет до сброса окна;
- загрузка ≥ `HARNESS_QUOTA_THROTTLE_AT` или `allowed_warning` → один агент;
- недельные окна не расходуются быстрее, чем идёт неделя: допустимо использовать прошедшую долю недели плюс `HARNESS_QUOTA_PACE_SLACK`.

**force** (в шапке борда или `force: true` в `PATCH /scheduler/limits`) сохраняет лимит слотов вместо сброса до одного агента и пускает дальше `HARNESS_QUOTA_PAUSE_AT`. Останавливает выдачу только окно, которое Claude Code сообщил как `rejected`: запуски только упрутся в лимит и вернутся в очередь.

Если запуск упёрся в лимит, это не ошибка работы. Шаг возвращается в очередь без эскалации и после сброса окна продолжает ту же сессию. Action- и check-шаги Claude не используют и идут мимо scheduler'а. Concurrency воркера Celery должна быть не меньше `HARNESS_MAX_AGENTS` (и лимита, выставленного на лету); в compose она равна 6.

Надёжность. Каждый переход — это compare-and-set по `work_items.version`. Шаг воркера (`harness.step`) и запрос к человеку привязаны к версии item'а, поэтому повторная доставка, двойной клик или устаревший ответ ничего не сдвигают. Agent-шаг выполняется как обычная harness-задача: с её событиями (`/tasks/{task_id}/stream`), отменой, lease и verify-циклом. `harness.reconcile` в beat заново ставит в очередь шаги, которые потеряли enqueue или воркер которых упал до того, как сообщил вердикт.

Состояние фабрики хранится в Postgres. Redis по-прежнему держит очередь, события агентов и lease. Когда agent-шаг завершается, его задача и весь поток событий архивируются в Postgres (`task_transcripts`, ключ — `runs.task_id`), поэтому `/tasks/{id}`, `/tasks/{id}/events` и `/tasks/{id}/stream` отдают транскрипт run'а и после того, как Redis его удалил. Разовые задачи `/tasks` не архивируются. Схема версионируется через Alembic (`migrations/versions/`, применённая ревизия в `alembic_version`). `python -m app.migrate` (`make migrate`, разовый сервис `migrate` в compose) выполняет `alembic upgrade head` до старта api, worker и beat; сами они схему не трогают. БД, созданная до Alembic (таблицы есть, `alembic_version` нет), сначала помечается ревизией `0001`, затем обновляется; если в ней не хватает колонки этой ревизии, команда останавливается. Как менять схему: поправить модели в `app/db.py`, `make migrate`, `make revision m="что изменилось"` и проверить сгенерированный файл (autogenerate не видит переименований и заполнения данных). Тесты строят схему через `create_all`; `tests/test_db.py` падает, если модели и миграции расходятся.

## Виртуальные сотрудники

Кроме программистов, в проекте могут работать виртуальные сотрудники: агенты с ролью (`support`, `sales`), которые выполняют задачи без репозитория. Их единственные инструменты — коннекторы, плагины из `HARNESS_CONNECTORS`; shell, файлов и интернета у них нет. Задача идёт по [workflows/duty.yaml](../workflows/duty.yaml): за решением сотрудник обращается в инбокс, результат принимает человек. С сотрудником можно и переписываться в Telegram: бота запускает `python -m app.chat` (`make chat`), доступ дают одноразовые приглашения. Инструмент, который что-то меняет, сотрудник может только предложить применить: человек подтверждает действие (на доске, кнопкой в чате, через API или MCP-сервер), harness выполняет его один раз и записывает в журнал. Расписание даёт сотруднику регулярную работу или разовое напоминание. Всё это есть на доске, на экране «Employees». Встроенные коннекторы: `knowledge` (документы, только чтение), `mail` (почтовый ящик: чтение и ответы с подтверждением; у каждого сотрудника свои правила, кому отвечать) и `espocrm` (EspoCRM: чтение, правка сделок и заметки с подтверждением). Настройка, API и свой коннектор: [employees.ru.md](employees.ru.md). Планы: [roadmap-employees.ru.md](roadmap-employees.ru.md).

## MCP-сервер

`app/mcp_server.py` даёт любому MCP-клиенту (Claude Code, Claude Desktop, …) управлять фабрикой через инструменты: проекты (`list_projects`, `create_project`, `update_project`, `import_issues`), доска и истории (`get_board`, `get_inbox`, `wait_for`, `forecast_cost`, `get_item`, `create_item`, `create_plan`, `update_item`, `item_action` для start / run-now / cancel / reopen / open-pr, `delete_item`, `comment_item`, `answer_request`, `get_item_git`, `get_run_log`), scheduler (`scheduler_status`, `pause_scheduler`, `resume_scheduler`, `set_scheduler_limits`), `list_models`, память проекта (`list_notes`, `create_note`, `update_note`, `delete_note`, `copy_notes`, `export_notes`, `import_notes`) и workspaces (`list_workspaces`, `prune_workspaces`, по умолчанию dry run). Читающие и разрушающие инструменты помечены соответствующими MCP-аннотациями; терминал доски не выставлен.

Это клиент HTTP API, а не второй бэкенд, поэтому каждый вызов проходит те же проверки, что и доска. API отдаёт его по streamable HTTP на `/mcp` за тем же токеном (без токена — только локальные запросы):

```bash
claude mcp add -s user --transport http factory http://localhost:8000/mcp
# удалённо: claude mcp add -s user --transport http factory https://factory.example/mcp --header "Authorization: Bearer …"
```

`-s user` делает сервер доступным во всех проектах, а не только в текущей папке. Есть и stdio: он ходит на `HARNESS_API_URL` (по умолчанию `http://localhost:8000`) с `HARNESS_API_TOKEN`:

```bash
claude mcp add -s user factory -- uv run --directory /path/to/agent-harness python -m app.mcp_server
make mcp   # то же самое вручную
```

Все инструменты, их эндпоинты и что не выставлено: [mcp-server.ru.md](mcp-server.ru.md).

## Как работает issue-флоу

1. **Триггер.** Задачу ставит `POST /issues/run` или beat, который раз в `HARNESS_ISSUE_POLL_SECONDS` опрашивает `HARNESS_ISSUE_REPOS` и забирает issues с меткой `agent`. Ставить метки могут только участники с правами triage, поэтому любой посторонний не сможет натравить агента на свой текст.
2. **Подготовка.** Harness клонирует репозиторий и создаёт ветку `agent/issue-N`. Метка меняется на `agent:in-progress`.
3. **Агент.** Получает текст issue, комментарии к нему и «definition of done»: тесты, линтеры, документация, коммиты. Делать push агенту запрещено.
4. **Verify.** Harness сам запускает `verify_command`. Если команда упала, сессия возобновляется с её выводом, до `verify_attempts` раз.
5. **Публикация.** Harness пушит ветку (`--force-with-lease`), открывает PR с `Closes #N`, оставляет комментарий в issue и ставит метку `agent:pr-open`. При ошибке ставится `agent:failed` и пишется комментарий с причиной.

Push идёт в ветку с PR, а не в `main`: production-готовность подтверждают CI и ревью.

## Надёжность

- `acks_late` + `prefetch=1`: если воркер упал, сообщение доставляется повторно. Повторная доставка не запускает агента заново в той же задаче: атомарный claim (Lua) переводит такую задачу в `failed: worker lost`.
- Agent-шаг фабрики, воркер которого упал, не эскалируется: оборванный прогон отбрасывается, и шаг запускается снова, продолжая оборванную сессию с просьбой проверить workspace и продолжить. После `HARNESS_RESTART_LIMIT` (3) таких рестартов за один заход в состояние следующее падение завершает шаг с `restart_limit`, который уходит в `next.error` (в story — к человеку).
- Lease с heartbeat и reaper в beat: задачи упавших воркеров помечаются failed примерно через 30 секунд, а не через `visibility_timeout`.
- `session_id` сохраняется сразу при старте. Отменённую, упавшую или зависшую по таймауту задачу можно продолжить через `parent_task_id`.
- Готовые задачи и их события хранятся в Redis `HARNESS_RESULT_TTL_SECONDS` (по умолчанию 7 дней); run'ы фабрики до этого архивируются в Postgres.

## GitHub App

Вместо одного PAT проект может работать через GitHub App: доступ только к репозиториям, выбранным при установке, и токены на 1 час.

1. Создайте App на github.com/settings/apps/new: права Contents, Issues, Pull requests, Actions (read/write), Checks и Commit statuses (read), доступ «Only on this account». В Setup URL укажите `<host>/board` и включите «Redirect on update».
2. Сгенерируйте private key и задайте `HARNESS_GITHUB_APP_ID`, `HARNESS_GITHUB_APP_SLUG`, `HARNESS_GITHUB_APP_PRIVATE_KEY` (или `_FILE`).
3. На доске откройте меню проекта → «New project…», затем «Install the app or change repositories». После установки нажмите «Refresh», выберите установку и репозиторий.

Токен выпускается на один репозиторий проекта и перевыпускается за 5 минут до истечения. Срок жизни (1 час) задаёт GitHub, изменить его нельзя. Проекты без установки используют `HARNESS_GITHUB_TOKEN`. Поллер issues (`HARNESS_ISSUE_REPOS`) и `/issues/run` пока работают только с ним.

## GitHub webhook

Без webhook'а beat раз в `HARNESS_CHECKS_POLL_SECONDS` (30 с) спрашивает GitHub о каждом item'е в `ci` и `awaiting_merge`: 120–240 запросов в час на item, и при многих story это упирается в rate limit. С ним GitHub сам сообщает о событиях, и перепроверяются только те item'ы, которых они касаются:

1. Придумайте случайный секрет (`openssl rand -hex 32`) и задайте `HARNESS_GITHUB_WEBHOOK_SECRET`.
2. Payload URL `<host>/github/webhook`, content type `application/json`, тот же секрет. События: Check runs, Check suites, Statuses, Pull requests.
   - GitHub App: настройки App → Webhook (Active). Для Statuses нужно право «Commit statuses: read» (см. настройку App выше).
   - PAT: Settings → Webhooks репозитория.
3. Перезапустите beat: опрос становится запасным, раз в `HARNESS_CHECKS_FALLBACK_POLL_SECONDS` (по умолчанию 300 с), — на случай потерянных доставок и для `no_checks`/`timeout`, которые поэтому срабатывают с опозданием до этого интервала.

Доставки проверяются по HMAC в `X-Hub-Signature-256`, а не по API-токену; событие лишь запускает перепроверку через GitHub и само ничего не решает. Без секрета endpoint отвечает 404.

## Исходящий webhook

Фабрика может сама сообщать другой системе (чат-боту, автоматизации, другому агенту), что story ждёт человека или завершилась, и следить за доской не нужно:

1. Задайте `HARNESS_NOTIFY_WEBHOOK_URL` и `HARNESS_NOTIFY_WEBHOOK_SECRET` (`openssl rand -base64 32`; без секрета сервисы не запустятся).
2. Перезапустите api, worker и beat.

| Событие | Когда |
|---|---|
| `item.waiting` | во входящих появился запрос: у planner'а вопросы, PR ждёт merge, workflow застрял |
| `item.succeeded` | story завершена: PR влит, уроки (если есть) записаны |
| `item.failed`, `item.cancelled` | story закончилась без merge |

```json
{
  "type": "item.waiting",
  "timestamp": "2026-12-24T12:00:00+00:00",
  "data": {
    "project": {"id": "…", "slug": "app", "repo": "acme/app"},
    "item": {"id": "…", "kind": "story", "title": "Add greeting", "state": "awaiting_merge", "version": 9, "pr_url": "https://github.com/acme/app/pull/7"},
    "from_state": "merge",
    "verdict": "manual",
    "actor": "engine",
    "request": {"id": "…", "question": "The PR is open. …", "options": ["merged", "update", "rework", "abandon"]}
  }
}
```

В остальных событиях `request` равен `null`. Ответить на запрос можно на доске, через API или MCP-инструментом `answer_request` по его `id`.

- **Подпись.** Запросы следуют [Standard Webhooks](https://www.standardwebhooks.com) (`webhook-id`, `webhook-timestamp`, `webhook-signature`), поэтому их проверяют готовые библиотеки с тем же секретом.
- **Доставка.** Как минимум один раз, обычно в пределах 10 секунд. Событие сохраняется в одной транзакции со сменой состояния, поэтому при падении процесса не теряется. Если за 10 секунд не пришёл ответ 2xx, будет ещё 7 попыток примерно за 22 часа. Каждую неудачу worker пишет в лог, а таблица `webhook_deliveries` в Postgres хранит результат 7 дней.
- **Повторы и порядок.** Одно событие может прийти дважды (с тем же `webhook-id`), а события могут прийти не по порядку: сравнивайте `item.version`, он растёт с каждой сменой состояния.
- **Охват.** Один URL на все проекты. Сообщается только об item'ах доски, но не о запусках через `/tasks` и `/issues/run`. Тело запроса именно такое; для сообщений людям есть каналы, описанные ниже.

## Каналы уведомлений

Те же события можно отправлять людям в виде сообщений. Канал — это плагин, его включает `HARNESS_NOTIFY_CHANNELS` (JSON-список), вместе с webhook'ом или без него: `["whatsapp"]`, `["whatsapp", "telegram"]`. Задайте переменную для api, worker и beat, выполните `make migrate` и перезапустите их; если настроек канала не хватает, сервисы не запустятся.

По умолчанию канал сообщает о `waiting`, `succeeded` и `failed`; список меняет `HARNESS_<КАНАЛ>_EVENTS` (четвёртое событие — `cancelled`). Каждому получателю идёт отдельная доставка с теми же повторами, что у webhook'а, поэтому изредка сообщение может прийти дважды. Связь односторонняя: на запросы отвечают на доске. Названия story и вопросы уходят на серверы Meta или Telegram.

**WhatsApp** (Business Platform, Cloud API)

1. В приложении Meta с продуктом WhatsApp возьмите phone number ID и создайте токен системного пользователя с правом `whatsapp_business_messaging`. Временный токен из панели истекает в течение суток.
2. Создайте шаблон `agent_harness_update`, категория Utility, язык English (`en`), с таким текстом и дождитесь одобрения. Написать первым бизнес может только по одобренному шаблону:

   ```
   Agent update: {{1}}
   Project: {{2}}
   Story: {{3}}
   Details: {{4}}
   Sent by your agent harness.
   ```

3. Задайте `HARNESS_WHATSAPP_TOKEN`, `HARNESS_WHATSAPP_PHONE_NUMBER_ID` и `HARNESS_WHATSAPP_RECIPIENTS` (`["+491701234567"]`, люди, согласившиеся получать сообщения). Другой шаблон или язык: `HARNESS_WHATSAPP_TEMPLATE`, `HARNESS_WHATSAPP_TEMPLATE_LANGUAGE`; параметров должно быть те же четыре.

Сообщения по шаблону Meta тарифицирует. Доставка считается успешной, когда API принял сообщение: дошло ли оно до телефона, Meta сообщает только в свои webhook'и, а harness их не принимает. Если сообщение отклонено, worker пишет в лог код ошибки Meta.

**Telegram**: создайте бота у @BotFather, напишите ему (или добавьте в группу) и задайте `HARNESS_TELEGRAM_TOKEN` и `HARNESS_TELEGRAM_CHAT_IDS` (`[123456789]`).

Вместо переменной токен можно сохранить на доске (More → Telegram bot…). Задайте `HARNESS_SECRETS_KEY` (`openssl rand -base64 32`, одинаковый во всех процессах) и `HARNESS_API_TOKEN`, затем выполните `make migrate`. Токен хранится зашифрованным, обратно не показывается, `make chat` подхватывает новый за несколько секунд. Если задан `HARNESS_TELEGRAM_TOKEN`, действует он. Файл `.env` harness оставляет доступным только владельцу (права 600).

**Свой канал**: модуль с функцией `create()`, которая возвращает `Channel` (см. [app/channels/__init__.py](../app/channels/__init__.py); короткий пример — `telegram.py`). Положите его в `app/channels/` и укажите имя либо установите туда, откуда его могут импортировать сервисы, и укажите путь через точку, например `["acme_harness.sms"]`.

## Безопасность

У агента есть Bash, а текст issue может прийти от постороннего человека. Учитывайте следующее:
- воркер работает в контейнере под непривилегированным пользователем;
- GitHub-токен (или private key GitHub App) используется только harness'ом: он передаётся через `-c http.extraheader`, а не хранится в `.git/config`, и удаляется из env воркер-процессов;
- `allowed_tools`, `max_turns`, `max_budget_usd` и timeout ограничивают каждую задачу;
- Bash агента по умолчанию работает в OS-sandbox Claude Code (запись только в workspace, файлы с секретами недоступны, ключ или токен провайдера модели из Bash не виден; на Linux нужны bubblewrap и socat, они есть в Docker-образе; в контейнере нужны ещё непривилегированные user namespaces и свежий `/proc`, поэтому compose даёт worker'у seccomp-профиль и `systempaths=unconfined`; хосту с Ubuntu 24.04 и новее нужны ещё `apparmor=unconfined` и профиль AppArmor из [docker/apparmor-bwrap](../docker/apparmor-bwrap); если sandbox всё равно не запускается, доска показывает предупреждение). `HARNESS_SANDBOX=false` отключает sandbox, и тогда Bash читает `.env`, `/proc/1/environ` и argv чужих процессов (включая git-токен): отключайте только для доверенных задач;
- verify-команда исполняет то, что написал агент (тесты, `Makefile`, `conftest.py`), поэтому она тоже в песочнице: `codex sandbox` (Codex CLI есть в Docker-образе, для `make dev` его нужно установить). Писать можно только в workspace (`.git` только на чтение), общие кэши пакетов и свой `TMPDIR`; чужие workspace и файлы с секретами не читаются, чужие процессы не видны, сеть ограничена `HARNESS_ALLOWED_DOMAINS`. Поэтому тесты, которым нужна база или другой сервис вне песочницы, там упадут: поднимайте его внутри самой команды (loopback работает). Команда получает только `PATH`, `HOME`, локаль и подобное; остальные нужные переменные перечислите в `HARNESS_VERIFY_ENV` (JSON-список). Если песочница не стартует, запуск падает ещё до агента. `HARNESS_VERIFY_SANDBOX=false` (или `HARNESS_SANDBOX=false`) запускает команду без ограничений, только для доверенных задач. Эти границы проверяет `make test-sandbox` на настоящей песочнице;
- свой git в workspace harness запускает с отключёнными хуками и `fsmonitor`, потому что агент может писать в `.git`;
- для продакшена стоит изолировать каждую задачу отдельно: свой контейнер или microVM, egress-фильтр. Можно также включить `sandbox` в `ClaudeAgentOptions`.
