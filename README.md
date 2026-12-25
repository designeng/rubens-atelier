# rubens-atelier

**English** · [Русский](docs/readme.ru.md)

<img width="1511" height="641" alt="image" src="https://github.com/user-attachments/assets/8bd804ca-ece8-4e1d-9fb3-c2a9a1d8ee4e" />

A software factory in the spirit of Rubens' workshop. Coding agents work as apprentices: they plan, implement, pass CI and open the PR. You are the master who reviews it and signs off with a merge. It works on GitHub issues and on projects built from scratch.

Under the hood it is an HTTP service that runs coding agents as long-running background tasks on FastAPI, Celery and Redis. The model id picks the agent: Claude Code ([Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk)) by default, Claude Code against OpenRouter, or the Codex CLI (see [Providers](#providers)).

The core flow: an agent picks up a GitHub issue, implements it, runs the checks, pushes a branch and opens a PR.

<p align="center"><img src="docs/architecture.svg" alt="Task flow: client → Redis → Celery worker → coding agent" width="100%"></p>

## Running

```bash
cp .env.example .env          # ANTHROPIC_API_KEY (or another provider's key), HARNESS_API_TOKEN, HARNESS_GITHUB_TOKEN
docker compose up -d --build  # redis, postgres, migrate (one-off), api :8000, worker, beat
```

Board: http://localhost:8000/board (when the server sets `HARNESS_API_TOKEN`, the board asks for it; later it's under ⋯ → API token).

Without `HARNESS_API_TOKEN` the API accepts only requests from this machine: a loopback client, a loopback `Host` (no DNS rebinding) and no `Origin` of another site. That is enough for `make dev`. Under compose the host's requests reach the container from the Docker gateway, so set the token there. Behind a reverse proxy on the same host, the proxy must send `X-Forwarded-For`, or set the token. Compose publishes Redis and Postgres on `127.0.0.1` only.

The agent inside the container needs a key for its provider. For Claude Code (the default) that is `ANTHROPIC_API_KEY`, or `CLAUDE_CODE_OAUTH_TOKEN` instead, which `claude setup-token` issues; the login from the host keychain does not reach the container. OpenRouter needs `HARNESS_OPENROUTER_API_KEY` and Codex `HARNESS_CODEX_API_KEY` (see [Providers](#providers)).

Kubernetes: a Helm chart in `deploy/helm/rubens-atelier`, see [docs/kubernetes.ru.md](docs/kubernetes.ru.md) (in Russian).

Local development: `make dev` starts Redis and Postgres in Docker, migrates the schema (`make migrate`), then the api, worker and beat on the host (Ctrl-C stops all three). See `make help` for the other targets.

Locally without Docker, with your own Redis and Postgres:

```bash
uv sync
uv run python -m app.migrate                                    # schema up to date before anything starts
uv run uvicorn app.api:app --reload
uv run celery -A app.celery_app worker -l info --pool threads   # prefork+spawn does not work on macOS
uv run celery -A app.celery_app beat -l info
uv run pytest
uv run ruff check . && uv run pyright                           # or: make lint
```

CI (`.github/workflows/ci.yml`) runs pytest, ruff, pyright, `make web-test`, a Docker build (no push) and a render of the Helm chart on every pull request and on pushes to `main`. A `v*` tag (`make release`) publishes the image and the chart to GHCR (`release.yml`).

The landing page lives in `site/` (plain HTML, no build). `.github/workflows/pages.yml` publishes that folder alone to https://designeng.github.io/rubens-atelier/ whenever it changes on `main`.

### Board (web/)

The board is a Vue 3 + Vite + TypeScript app in `web/`. It needs Node 22 and pnpm (`corepack enable` provides the version pinned in `web/package.json`). `vite build` writes it to `app/static/dist/` (not committed), and `GET /board` serves it from there. Without a build `/board` shows a page asking to run `make web-build`; the API and the Python tests do not need Node.

- `make web-build`: install the dependencies and build the board. `make dev` runs it when `app/static/dist/` is missing; after changing `web/` rebuild or use the dev server.
- `make web-dev`: Vite dev server with hot reload at http://localhost:5173/board/. API requests go to http://localhost:8000, so run `make api` (or `make dev`) next to it.
- `make web-test`: type check (`vue-tsc --noEmit`) and unit tests (Vitest). Inside `web/`: `pnpm typecheck`, `pnpm test`.

The theme button in the top bar cycles Auto, Day and Midnight and is remembered per browser. Auto follows the OS colour scheme; Day and Midnight pin the light and dark palette.

The Docker image builds the board itself in a Node stage.

## API

| Method | Path | |
|---|---|---|
| `POST` | `/tasks` | Arbitrary task (`prompt`, optionally `repo_url`, `verify_command`, `model`, `effort`, `allowed_tools`, `max_budget_usd`, `lean_context`, …) |
| `POST` | `/issues/run` | `{repo, number, verify_command?, prompt?}`: work on an issue from start to PR |
| `GET` | `/tasks/{id}` | Status, result, cost, `session_id`, `pr_url` |
| `GET` | `/tasks/{id}/stream` | SSE: history and live events until the task finishes, supports `Last-Event-ID` |
| `GET` | `/tasks/{id}/events?after=` | The same events, paginated |

| `POST` | `/tasks/{id}/cancel` | Cancel: a queued task is removed at once, a running one stops within about 2 seconds |
| `GET` | `/tasks?status=` | Task list |

Above the columns the board has a search by title or issue number and filters by reason, employee and urgency; the project menu shows how many decisions wait in each project. The states of the shipped workflows read as words there (`awaiting_merge` is "PR ready to merge", `needs_human` "Stuck"); a custom workflow's own state names are shown as they are.

On the board, **Session** (in a story's "Now" block and next to each run on its Runs tab) shows an agent run's full session: prompt, text, thinking, tool calls with their results, verify output and the result. It reads `/tasks/{id}/stream` and updates live until the run ends, reconnecting from the last event if the connection drops. Event strings are clipped at 8000 characters. Factory runs stay viewable after Redis expires them, from the Postgres archive (see below).

Observability. `GET /healthz` (no token) pings Redis and Postgres, each with a 2-second timeout: it answers `200 {"ok": true, "redis": true, "postgres": true}`, or `503` with the failing dependency set to `false`. It also has a `sandbox` field: on start the worker probes bubblewrap and logs an error with the fix when it does not work, and `/healthz` shows the result as `true`, `false` (with a short `sandbox_detail`) or `null` (no worker has reported yet; the last report stays until the next worker start overwrites it, see `checked_at`). It is a warning only and never changes `ok` or the status code. `GET /metrics` (bearer token) is Prometheus text computed on each scrape: `harness_queue_depth` (messages in the Celery queue), `harness_tasks{status}` (the newest 200 tasks in Redis), and, from the Postgres `runs` of the last 24 hours, `harness_runs{status}`, `harness_run_cost_usd_sum`, `harness_run_tokens_sum{kind}` (`input`, `cache_read`, `cache_write`, `output`), `harness_run_failed_tool_calls_sum`, `harness_run_duration_seconds_sum` / `_count` (finished runs) and `harness_run_success_ratio` (succeeded / (succeeded + failed), 0 when there are none). They are gauges over the window, not counters.

Lean context. `HARNESS_LEAN_CONTEXT=true` (or `"lean_context": true` on a task) starts the agent with as little context as possible: a short system prompt instead of Claude Code's preset and no CLAUDE.md or skills preloaded (the agent reads the repo's docs when it needs them). The sandbox and secret-file rules stay as they are. On the board a story's **Context** picker (under **Advanced**: default, full, lean) overrides the harness default for that story. In a lean story each agent step starts a new session that the artifacts carry, instead of resuming the role's previous one; a step cut short by the turn limit, a subscription limit or a lost worker still resumes its session. Without lean, a `resume` state continues the role's session while that is small: while its last request read at most `HARNESS_RESUME_MAX_CONTEXT_TOKENS` (60000; 0 = no limit). Every request re-reads the whole session, so past that the visit starts a new session from the artifacts instead; work cut short (turn limit, subscription limit, lost worker) always continues. A resumed session gets a short prompt with only the artifacts produced since that role's previous run, because it has already seen its instructions, the task and the rest.

Every agent, lean or not, gets only the allowed tools' definitions (a tool disallowed outright, like the reviewer's Write and Edit, is left out too): the rest of Claude Code's built-in tools would be re-read on every request, about 10k tokens. Its system prompt also carries short rules for the sandbox (Read/Grep/Edit for files, one plain command per Bash call, no `cd`, no environment changes), since every refused command costs a turn.

The context size (the tokens the model read on its latest request) shows in a running step's progress, in the Session header and, in the log, at a session's start and on each resume. A finished run records its tokens (uncached input, cache reads, cache writes, output, summed over its requests), the context of its last request and how many tool calls failed; the board shows them under each run on the Runs tab, and `/metrics` sums them.

Follow-up: `POST /tasks {"prompt": "...", "parent_task_id": "<id>"}` continues the same Claude session in the same workspace. For an issue task it pushes to the same branch, and the PR updates.

```bash
curl -X POST localhost:8000/issues/run -H "Authorization: Bearer $HARNESS_API_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"repo": "acme/app", "number": 42, "verify_command": "make test"}'
```

## Providers

The model id picks the provider, wherever a model can be set: a story's picker, a workflow state's `model`, a task, `HARNESS_DEFAULT_MODEL`. Add the ones you use to `HARNESS_MODELS` to offer them on the board.

| Model id | Runs on | Auth |
|---|---|---|
| `claude-sonnet-5-5` | Claude Code | `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` |
| `openrouter/<slug>`, e.g. `openrouter/anthropic/claude-opus-5` | Claude Code, against OpenRouter | `HARNESS_OPENROUTER_API_KEY` |
| `codex/<model>`, e.g. `codex/gpt-5.5` | Codex CLI (`codex exec`; in the Docker image) | `HARNESS_CODEX_API_KEY`, or the CLI's saved `codex login` outside a container |

What differs from Claude:

- **Budgets.** These runs report no cost in USD: Codex gives only tokens, and Claude Code's estimate says nothing about OpenRouter's bill. So a story or project with a budget refuses to start them (verdict `budget`), and `HARNESS_DEFAULT_MAX_BUDGET_USD` doesn't limit them. Set a credit limit on the OpenRouter key or in the OpenAI project instead. Their spending doesn't appear on the board.
- **OpenRouter models.** All of Claude Code's requests, subagents and background ones included, go to the chosen model. OpenRouter only guarantees compatibility with Anthropic's own models; other models may misbehave with Claude Code's tools.
- **Codex permissions.** The sandbox matches Claude's: writes only in the workspace (and `.git`), the harness's secret files and Codex's `auth.json` unreadable, and the agent's shell gets no credentials. The role's `disallowed_tools: [Write, Edit]` makes the whole workspace read-only, so a reviewer's tests can't write there either. Limits Codex can't enforce fail the run instead of being ignored: `HARNESS_BASH_ALLOWED_COMMANDS`, `allowed_tools` and other `disallowed_tools`.
- **Codex turn limit.** `max_turns` counts tool calls, and the run is stopped when they exceed it. Codex doesn't report a command the sandbox blocked, so those aren't counted or shown; the task timeout still applies.
- **Repo docs.** Codex reads `AGENTS.md`, then `CLAUDE.md`; lean context skips both. Its global `~/.codex/AGENTS.md`, if any, may still apply.
- **Limits.** Scheduler pacing follows Claude's subscription windows only, and it holds back stories on every provider. A Codex limit fails the run (`model_error`) instead of requeueing it.

Changing a story's model to another provider starts new sessions, since a session can't move between them. The new session gets the full artifacts.

## Factory: projects, board, workflows

The factory runs on top of tasks. A **project** is a tenant with its own repository and its own `verify_command`. A project holds **work items** (epic, story, task), and each item moves through its own **workflow**.

A workflow is a deterministic state machine in [workflows/](workflows/). The agent does not choose the next step. It returns a verdict (an enum via structured output), and `next` maps that verdict to the next state. State types:

| | |
|---|---|
| `agent` | a role from [prompts/](prompts/)`<role>.md` works in the item's workspace; options `verify`, `resume` (continue its previous session), `verdicts`, `disallowed_tools`, `diff` (the branch's commits and diff against the base go into the prompt, cut at 40k characters) |
| `action` | a built-in harness step, e.g. `open_pr` |
| `check` | an external condition evaluated without holding a worker, on GitHub webhooks and by beat; currently `ci` |
| `human` | a request to the inbox with answer options; the answer moves the item on |
| `terminal` | `succeeded`, `failed` or `cancelled` |

`max_visits` and `on_exhausted` guard against endless loops, such as implement ⇄ review ping-pong. If a verdict is missing from `next`, the item goes to `next.error`, and if that is missing too, to `failed`.

An agent run that ends without a result gives its failure reason as the verdict: `turn_limit`, `budget`, `model_error`, `verify_failed`, `timeout`, `crashed`, `workspace`, `restart_limit` (see `FailureReason` in `app/models.py`). An agent state can route any of them in `next`; the rest go to `next.error` as before. In `story.yaml` an implementer that runs out of turns continues its session in another `implement` visit, bounded by `max_visits`. The reason is also stored on the harness task (`failure_reason` in `/tasks/{id}` and in the final `status` event).

[workflows/story.yaml](workflows/story.yaml): `plan` (read-only, no shell: Read, Grep, Glob) → `implement` (with verify) → `sync_base` → `review` (fresh session, no Write/Edit, the change in its prompt) → `publish` (push + PR) → `ci` → `merge` → `awaiting_merge` (human) → `reflect` (lessons from the story's corrections, see [docs/memory.md](docs/memory.md)) → `done`. With the project's `auto_merge` on, `merge` merges the reviewed, green PR itself and the story is done; otherwise, or when GitHub refuses the merge (branch protection, conflicts), the PR waits for a human, and the `merge` artifact says why. `changes_requested` sends the item back to `implement`, and the implementer continues its session with the review comments.

**Drift guards.** They are plain code and start no extra agent runs. `scope: true` (the planner) makes the answer list the files the plan touches; a `diff` state's prompt then starts with the files that deviate from it, for the reviewer to judge (the project's `scope_check`, on by default, turns this off). `read_only: true` (the reviewer) pins the commit before the run and puts the workspace back to it afterwards, since Bash can write even without Write/Edit; `publish` right after it refuses any other commit or uncommitted changes. Publishing by hand skips the review and this check.

**sync_base** merges the latest base branch into the story's branch, so stories running in parallel build on each other's merged work and their PRs don't conflict. It merges rather than rebases, so reviewed history stays intact. On a conflict the merge is left in progress and the story goes to `resolve_conflicts`; the `sync_base` artifact lists the conflicted files. There the implementer resolves them and commits, on a visit limit separate from `implement`'s, and then the story goes through `sync_base` and review again. In `awaiting_merge`, the `update` option runs `sync_base` for an open PR when the base branch has moved on or GitHub reports conflicts. With the project's `auto_merge` on, the `merge` check does this by itself when GitHub reports conflicts, and the story returns to In progress; without it, the PR waits for a person to choose `update`.

The planner writes a `planner` artifact: approach, files, test plan, risks. The implementer follows the plan, and the reviewer checks the result against it. If human decisions are needed (`needs_clarification`), the item goes to `clarify`. The human's answer sends it back to `plan`, and the planner continues its session with the answer. If a story does not fit in one PR (`too_big`), it goes to `needs_human` with a proposed split; from there it can be sent to `replan` with a comment. The plan is approved without a human; if you want one, make a workflow variant with an `approve_plan` state.

**CI gate.** `check: ci` looks at GitHub check runs and commit statuses on the PR's pushed head commit when a webhook reports a finished check (see [GitHub webhook](#github-webhook)), and in any case every `HARNESS_CHECKS_POLL_SECONDS` (`HARNESS_CHECKS_FALLBACK_POLL_SECONDS` with webhooks on). It judges once every check has finished. If every failed check also fails on the head of the base branch, the verdict is `preexisting` and the item goes to a human. Otherwise failed GitHub Actions jobs are rerun, once per commit (the `ci_rerun` artifact records it), and only what fails again sends the item back to `implement`; without the right to rerun jobs (Actions read/write) it goes back at once. A check that waits for a person (`action_required`) goes to a human. The `ci` artifact contains the names of the failed checks, links and the tail of the GitHub Actions log. After the fix, the same push updates the PR. If no checks appear within `grace_seconds`, the result is `no_checks`: in a story, such an item waits for a human to merge it, even with `auto_merge` on, unless the project has `merge_without_ci` on. If there is no result within `timeout_seconds`, rerun included, the item goes to a human.

Steps pass **artifacts** to each other: the implementer's summary, the review, human comments, errors. Each next prompt gets the latest version of every artifact, except `harness_issues`: problems with the environment an agent reports in its answer (a missing tool or file, a refused credential), kept on the board for a person. Every agent's prompt also states its run's limits (turns, and money for priced models) and what happens when they run out. The workspace (a clone on branch `agent/<kind>-<id>`) is shared by all of an item's steps. A repository without a single commit is seeded with an empty `Initial commit` on the base branch first, so a project can start from a freshly created repo. When the item reaches a `succeeded` terminal state (the PR is merged), the engine enqueues `harness.cleanup_workspace` and the worker deletes the workspace. Failed and cancelled items keep it, because reopening them reuses it.

| Method | Path | |
|---|---|---|
| `POST` | `/projects` | `{slug, repo, base_branch?, verify_command?, auto_merge?, merge_without_ci?, scope_check?, budget_usd?}`. With the server's token the repository is checked on GitHub: 422 when GitHub says the token can't use it; when GitHub doesn't answer the project is created and `warning` says it wasn't checked. On the board `slug` is **Short name** and `verify_command` is **Test command** |
| `PATCH` | `/projects/{slug}` | `{base_branch?, verify_command?, auto_merge?, merge_without_ci?, scope_check?, budget_usd?}`; `null` clears a value; `slug`, `repo` and `installation_id` cannot be changed |
| `POST` | `/projects/{slug}/items` | `{title, body, kind?, workflow?, parent_id?, issue?, budget_usd?, priority?, blocked_by?, start?, auto_start?}`. `priority` (-100..100, default 0) is the urgency picked in the "New story" dialog (Low -10, Normal 0, High 10, Urgent 50): higher goes first among steps waiting for a slot; it does not pre-empt running agents and per-project caps still apply. `blocked_by` lists up to 20 items of the same project that must succeed before this one can start (`start` then answers 409 naming them; a failed or cancelled blocker keeps blocking until it is reopened and succeeds or removed from the list; a cycle is a 422). A dependent with `auto_start` starts by itself once every blocker has succeeded (at once if they already have); others stay in the backlog and the board marks them `ready` (READY badge) |
| `POST` | `/projects/{slug}/plan` | `{epic?: {title, body?, priority?, model?, lean_context?, budget_usd?}, items: [{key, …the fields above}]}` creates an epic and up to 100 items at once, all or nothing. An item's `blocked_by` names items of the plan by `key` or existing items by id; items without `parent_id` go under the epic. A cycle or bad reference is a 422, a `start` on an item with unfinished blockers a 409. Answers `{epic, items: {key: item}}` |
| `POST` | `/projects/{slug}/import-issues` | Put the repo's open GitHub issues (PRs left out, up to 1000) into the backlog as stories linked to their issue, so the PR closes it; nothing starts. An issue that already has an item in any state is skipped. An issue whose author is not the repo's OWNER, MEMBER or COLLABORATOR (or whose association is unknown) is imported flagged `external`: its text is untrusted, the board shows an "External author" badge, and starting it answers 409 until confirmed with `?confirm_external=true` (the board asks in a dialog). Stories imported before this flag existed are not flagged. Returns `{imported, skipped}`; the board's "Import issues" button calls it |
| `GET` | `/projects/{slug}/board` | Columns backlog, working, needs_human, done, failed. The done column holds the `done_limit` most recently updated items (query param, default 50, max 500); their total is in the `X-Done-Total` header, and the number of notes agents proposed that wait for review in `X-Proposed-Notes` |
| `GET` | `/projects/{slug}/inbox` | Open requests to a human |
| `GET` | `/items/{id}` | Item, transition history, runs, artifacts, open request |
| `PATCH` | `/items/{id}` | `{title?, body?, priority?, model?, budget_usd?, blocked_by?, auto_start?}`, also on the board (**Edit**; the model through the **Model** picker, which saves right away). A step waiting for a slot starts with the changes, a running one picks them up from the next agent step; a new priority reorders the queue right away |
| `GET` | `/models` | The models offered by the board's picker (`HARNESS_MODELS`) and `HARNESS_DEFAULT_MODEL`; also the `lean_context` default and whether the `terminal` is on |
| `POST` | `/items/{id}/start`, `/items/{id}/cancel` | |
| `POST` | `/items/{id}/exec` + `GET /items/{id}/exec/{exec_id}` | Run a shell command in the story's workspace (board terminal; the story panel shows a Terminal block when the story has a branch). Off by default: needs `HARNESS_TERMINAL_ENABLED=true` and `HARNESS_API_TOKEN`; refused while an agent works there; runs on the worker, without `HARNESS_*` in its environment, killed after `HARNESS_TERMINAL_TIMEOUT_SECONDS` |
| `GET` | `/workspaces?size=&phase=&project=` | Every workspace on the volume: the story or task that owns it, size, `phase` (`orphan`, `finished`, `failed`, `idle`, `busy`) and whether it is `removable`. `size=false` skips the disk usage |
| `DELETE` | `/workspaces/{id}` | Remove one workspace (story or task id). 409 while an agent, an action or a terminal command uses it or a person is about to continue in it; a failed story loses unpushed commits. The worker deletes it (the API's volume is read-only), so list again to see the result |
| `POST` | `/workspaces/prune` | `{older_than_hours?, include_failed?, dry_run?}`: remove the workspaces of finished and deleted stories and tasks; `include_failed` adds failed, cancelled and backlog ones. Set `HARNESS_WORKSPACE_TTL_HOURS` to do the first part hourly by itself |
| `POST` | `/items/{id}/open-pr` | Push the branch and open (or update) the PR now, skipping review and CI; a running agent is cancelled (the "Open PR" button in the story panel, after a confirmation) |
| `POST` | `/requests/{id}/answer` | `{option, comment?}`; the comment becomes an artifact for the next agent. `answered` and `rework` need one (409 without it). `merged` is checked with GitHub: 409 until the PR is merged there, 502 when GitHub can't be asked |
| `GET` | `/scheduler` | Busy slots, queue, capacity and its reason, subscription window state |
| `POST` | `/scheduler/pause`, `/scheduler/resume` | Stop or resume handing out new agent steps; running ones finish |
| `PATCH` | `/scheduler/limits` | `{max_agents?, max_agents_per_project?, force?}`: change the slot limits without a restart; `DELETE` returns to the settings |
| `POST` | `/github/webhook` | GitHub events (signed with `HARNESS_GITHUB_WEBHOOK_SECRET`, not the bearer token): re-check the items waiting on that commit or PR, see [GitHub webhook](#github-webhook) |

The board's **Workspaces** button shows the list and runs the cleanup with a preview first.

Project settings can also be edited on the board (**Settings**). A changed `verify_command` applies from the next agent step of every story, including running ones. A changed `base_branch` applies only to stories that have not created their workspace yet; started ones keep their base.

**Project memory.** Notes carry lessons (conventions, pitfalls, CI quirks) between a project's stories. Active notes go into every fresh agent session's prompt; notes proposed by agents wait for a person's approval. Notes can be copied between projects, exported and imported. Details and the `/projects/{slug}/notes…` and `/notes/{id}` endpoints: [docs/memory.md](docs/memory.md).

**Budgets.** A project and any work item may have a `budget_usd`; before an agent run starts the harness takes the tightest limit among the item, its parents and the project, and starts no agent when nothing is left. Details: [docs/budgets.md](docs/budgets.md).

**Scheduler.** Agent steps wait in a priority queue and are handed out only when a slot is free (`HARNESS_MAX_AGENTS`, `HARNESS_MAX_AGENTS_PER_PROJECT`, changeable on the fly); the pace follows Claude Code's subscription windows. Details, including `force`: [docs/scheduler.md](docs/scheduler.md).

Reliability. Every transition is a compare-and-set on `work_items.version`. A worker step (`harness.step`) and a human request are bound to the item's version, so a redelivery, a double click or a stale answer moves nothing. An agent step runs as a regular harness task, with its events (`/tasks/{task_id}/stream`), cancellation, lease and verify loop. `harness.reconcile` in beat re-enqueues steps that lost their enqueue or whose worker died before reporting a verdict.

Factory state lives in Postgres. Redis still holds the queue, agent events and leases. When an agent step finishes, its task and full event stream are archived to Postgres (`task_transcripts`, keyed by `runs.task_id`), so `/tasks/{id}`, `/tasks/{id}/events` and `/tasks/{id}/stream` keep serving a run's transcript after Redis has expired it. Ad-hoc `/tasks` runs are not archived. The schema is versioned with Alembic (`migrations/versions/`, applied revision in `alembic_version`). `python -m app.migrate` (`make migrate`, the one-off `migrate` service in compose) runs `alembic upgrade head` before the api, worker and beat start; they do not touch the schema themselves. A database created before Alembic (tables, no `alembic_version`) is stamped at revision `0001` first and then upgraded; if it lacks a column of that revision (checked against the frozen `REVISION_0001_COLUMNS` in `app/migrate.py`, not the current models), the command stops instead. Columns added in later revisions are applied by the upgrade; never add them to that constant. To change the schema: edit the models in `app/db.py`, `make migrate`, `make revision m="what changed"`, then review the generated file (autogenerate misses renames and data backfills). Tests build the schema with `create_all`; `tests/test_db.py` fails when the models and the migrations disagree.

## Virtual employees

Besides coding agents, a project can have virtual employees: agents with a role (`support`, `sales`, `analyst`) that do tasks without a repository. An employee's only tools are its connectors, plugins listed in `HARNESS_CONNECTORS`; it has no shell, files or internet. It works through [workflows/duty.yaml](workflows/duty.yaml): it asks in the inbox when it needs a decision, and a person accepts the result. Colleagues can also talk to it in Telegram: `python -m app.chat` (`make chat`) runs the bot, and one-time invites let people in. A tool that changes something is only proposed by the employee: a person approves the action (on the board, with a button in the chat, over the API or the MCP server), the harness carries it out once and keeps a journal. A process ([workflows/daily_deals.yaml](workflows/daily_deals.yaml)) takes one task through several employees in turn. Schedules give employees and processes regular work or a single reminder. All of this is on the board's Employees screen. Built-in connectors: `knowledge` (documents, read-only), `mail` (a mailbox: reading, and replies and new letters once approved; each employee has its own rules on whom to write to) and `espocrm` (EspoCRM: reading, and changes to deals and notes once approved). Setup, API and writing a connector: [docs/employees.ru.md](docs/employees.ru.md); what comes next: [docs/roadmap-employees.ru.md](docs/roadmap-employees.ru.md) (both in Russian).

## MCP server

`app/mcp_server.py` exposes the factory to any MCP client (Claude Code, Claude Desktop, …) as tools: projects (`list_projects`, `create_project`, `update_project`, `import_issues`), the board and stories (`get_board`, `get_inbox`, `wait_for`, `forecast_cost`, `get_item`, `create_item`, `create_plan`, `update_item`, `item_action` for start / run-now / cancel / reopen / open-pr, `delete_item`, `comment_item`, `answer_request`, `get_item_git`, `get_run_log`), the scheduler (`scheduler_status`, `pause_scheduler`, `resume_scheduler`, `set_scheduler_limits`), `list_models`, project memory (`list_notes`, `create_note`, `update_note`, `delete_note`, `copy_notes`, `export_notes`, `import_notes`), and workspaces (`list_workspaces`, `prune_workspaces`, a dry run unless told otherwise). Read-only and destructive tools carry the matching MCP annotations; the board terminal is not exposed.

It is a client of the HTTP API, not a second backend, so every call goes through the same checks as the board. The API serves it over streamable HTTP at `/mcp`, behind the API's token (local requests only when no token is set):

```bash
claude mcp add -s user --transport http factory http://localhost:8000/mcp
# remote: claude mcp add -s user --transport http factory https://factory.example/mcp --header "Authorization: Bearer …"
```

`-s user` makes it available in every project, not just the current folder. It also speaks stdio, calling `HARNESS_API_URL` (default `http://localhost:8000`) with `HARNESS_API_TOKEN`:

```bash
claude mcp add -s user factory -- uv run --directory /path/to/agent-harness python -m app.mcp_server
make mcp   # the same, by hand
```

Every tool, its endpoint and what is left out: [docs/mcp-server.ru.md](docs/mcp-server.ru.md) (in Russian).

## How the issue flow works

1. **Trigger.** A task is created by `POST /issues/run` or by beat, which polls `HARNESS_ISSUE_REPOS` every `HARNESS_ISSUE_POLL_SECONDS` and picks up issues labelled `agent`. Only collaborators with triage rights can set labels, so an outsider cannot point the agent at their own text.
2. **Preparation.** The harness clones the repository and creates branch `agent/issue-N`. The label changes to `agent:in-progress`.
3. **Agent.** Gets the issue text, its comments and a "definition of done": tests, linters, docs, commits. The agent is not allowed to push.
4. **Verify.** The harness runs `verify_command` itself. If it fails, the session resumes with its output, up to `verify_attempts` times.
5. **Publish.** The harness pushes the branch (`--force-with-lease`), opens a PR with `Closes #N`, comments on the issue and sets the `agent:pr-open` label. On error it sets `agent:failed` and comments with the reason.

The push goes to the PR branch, not to `main`: CI and review confirm production readiness.

## Reliability

- `acks_late` + `prefetch=1`: if a worker dies, the message is redelivered. Redelivery does not rerun the agent in the same task: an atomic claim (Lua) moves such a task to `failed: worker lost`.
- A factory agent step whose worker died is not escalated: the cut run is dropped and the step runs again, resuming the cut session with a prompt to check the workspace and carry on. After `HARNESS_RESTART_LIMIT` (3) such restarts in one state visit, the next crash ends the step with `restart_limit`, which goes to `next.error` (in a story, a human).
- Lease with heartbeat and a reaper in beat: tasks of dead workers are marked failed in about 30 seconds rather than after `visibility_timeout`.
- `session_id` is saved right at startup. A cancelled, failed or timed-out task can be continued via `parent_task_id`.
- Finished tasks and their events are kept in Redis for `HARNESS_RESULT_TTL_SECONDS` (7 days by default); factory runs are archived to Postgres before that.

## GitHub App

Instead of a single PAT, the project can work through a GitHub App: access only to the repositories selected at install time, and 1-hour tokens.

1. Create an App at github.com/settings/apps/new: permissions Contents, Issues, Pull requests, Actions (read/write), Checks and Commit statuses (read), access "Only on this account". Set Setup URL to `<host>/board` and enable "Redirect on update".
2. Generate a private key and set `HARNESS_GITHUB_APP_ID`, `HARNESS_GITHUB_APP_SLUG`, `HARNESS_GITHUB_APP_PRIVATE_KEY` (or `_FILE`).
3. On the board, open the project menu → "New project…", then "Install the app or change repositories". After installing, click "Refresh", pick the installation and the repository.

A token is issued for one project repository and reissued 5 minutes before it expires. The lifetime (1 hour) is set by GitHub and cannot be changed. Projects without an installation use `HARNESS_GITHUB_TOKEN`. The issue poller (`HARNESS_ISSUE_REPOS`) and `/issues/run` work only with it for now.

## Sign in with GitHub

People can sign in to the board with GitHub instead of sharing `HARNESS_API_TOKEN`, and the history then names who started, answered or approved. This is for a shared server and works only over HTTPS: with `HARNESS_GITHUB_CLIENT_ID` set and `HARNESS_PUBLIC_URL` not `https://…` the harness refuses to start. On your own machine use the token.

1. In the GitHub App's settings (or a new OAuth app) add the callback URL `<HARNESS_PUBLIC_URL>/auth/github/callback` and generate a client secret.
2. Set `HARNESS_GITHUB_CLIENT_ID`, `HARNESS_GITHUB_CLIENT_SECRET`, `HARNESS_GITHUB_ALLOWED_USERS` (JSON list of logins) and `HARNESS_PUBLIC_URL`, then restart the API.
3. Open the board at `HARNESS_PUBLIC_URL` and press "Sign in with GitHub".

Every allowed login has full access: there are no roles, and permissions on the repositories are not checked. Removing a login from the list ends its sessions at the next request. The token keeps working for the MCP server, scripts and `/metrics`; with login on, requests from this machine without either are refused, so set the token if you use the MCP server. The board terminal still requires the token to be set.

## GitHub webhook

Without a webhook, beat asks GitHub about every item in `ci` and `awaiting_merge` every `HARNESS_CHECKS_POLL_SECONDS` (30s), 120–240 requests per hour per item, which runs into the rate limit with many stories. With one, GitHub reports events and only the items they concern are re-checked:

1. Pick a random secret (`openssl rand -hex 32`) and set `HARNESS_GITHUB_WEBHOOK_SECRET`.
2. Payload URL `<host>/github/webhook`, content type `application/json`, the same secret. Events: Check runs, Check suites, Statuses, Pull requests.
   - GitHub App: the App's settings → Webhook (Active). Statuses use the "Commit statuses: read" permission (see the App setup above).
   - PAT: the repository's Settings → Webhooks.
3. Restart beat: polling becomes a fallback every `HARNESS_CHECKS_FALLBACK_POLL_SECONDS` (300s by default) for lost deliveries and for `no_checks`/`timeout`, which therefore land up to that much late.

Deliveries are verified by their `X-Hub-Signature-256` HMAC rather than the API token; an event only triggers a re-check against GitHub, never a verdict by itself. Without a secret the endpoint answers 404.

## Outgoing webhook

The factory can tell another system (a chat bot, an automation, another agent) when a story needs a person or has finished, so nobody has to watch the board:

1. Set `HARNESS_NOTIFY_WEBHOOK_URL` and `HARNESS_NOTIFY_WEBHOOK_SECRET` (`openssl rand -base64 32`; without a secret the services refuse to start).
2. Restart api, worker and beat.

| Event | When |
|---|---|
| `item.waiting` | a request appeared in the inbox: the planner has questions, the PR waits for a merge, the workflow is stuck |
| `item.succeeded` | the story is done: merged, and its lessons (if any) are written |
| `item.failed`, `item.cancelled` | the story ended without a merge |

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

`request` is `null` in the other events. To answer it, use the board, the API or the MCP tool `answer_request` with its `id`.

- **Signature.** Requests follow [Standard Webhooks](https://www.standardwebhooks.com) (`webhook-id`, `webhook-timestamp`, `webhook-signature`), so its libraries verify them with the same secret.
- **Delivery.** At least once, usually within 10 seconds. An event is stored in the same transaction as the state change, so a crash doesn't lose it. Anything but a 2xx within 10 seconds is retried 7 times over about 22 hours. The worker logs each failure, and `webhook_deliveries` in Postgres keeps the outcome for 7 days.
- **Repeats and order.** The same event can arrive twice (same `webhook-id`), and events can arrive out of order: compare `item.version`, which grows with every state change.
- **Scope.** One URL for all projects. Only board items are reported, not runs started with `/tasks` or `/issues/run`. The body is this JSON; for messages to people use the channels below.

## Notification channels

The same events can go to people as messages. A channel is a plugin; `HARNESS_NOTIFY_CHANNELS` (JSON list) turns it on, with or without the webhook: `["whatsapp"]`, `["whatsapp", "telegram"]`. Set it for api, worker and beat alike, run `make migrate` and restart them; a channel with missing settings stops them at startup.

By default a channel reports `waiting`, `succeeded` and `failed`; `HARNESS_<CHANNEL>_EVENTS` changes that (`cancelled` is the fourth). Each recipient is a separate delivery with the webhook's retries, so a rare repeat is possible. Messages are one way: requests are answered on the board. Story titles and questions leave for Meta's or Telegram's servers.

**WhatsApp** (Business Platform, Cloud API)

1. In a Meta app with the WhatsApp product, take the phone number ID and create a system user token with `whatsapp_business_messaging`. The temporary token from the dashboard expires within a day.
2. Create a template named `agent_harness_update`, category Utility, language English (`en`), with this body, and wait for its approval. WhatsApp lets a business write first only with an approved template:

   ```
   Agent update: {{1}}
   Project: {{2}}
   Story: {{3}}
   Details: {{4}}
   Sent by your agent harness.
   ```

3. Set `HARNESS_WHATSAPP_TOKEN`, `HARNESS_WHATSAPP_PHONE_NUMBER_ID` and `HARNESS_WHATSAPP_RECIPIENTS` (`["+491701234567"]`, people who agreed to get the messages). Another template or language: `HARNESS_WHATSAPP_TEMPLATE`, `HARNESS_WHATSAPP_TEMPLATE_LANGUAGE`; it must have the same four parameters.

Meta charges for template messages. A delivery counts as done when the API accepts it: whether it reached the phone is reported only to Meta's webhooks, which the harness doesn't receive. The worker logs Meta's error code for a rejected one.

**Telegram**: create a bot with @BotFather, send it a message (or add it to a group), and set `HARNESS_TELEGRAM_TOKEN` and `HARNESS_TELEGRAM_CHAT_IDS` (`[123456789]`).

The token can instead be saved on the board (More → Telegram bot…). Set `HARNESS_SECRETS_KEY` (`openssl rand -base64 32`, the same in every process) and `HARNESS_API_TOKEN`, then run `make migrate`. The token is stored encrypted, is never shown again, and `make chat` picks up a new one within seconds. `HARNESS_TELEGRAM_TOKEN` wins when set. The harness also keeps `.env` readable by its owner only (mode 600).

**Your own**: a module with `create()` that returns a `Channel` (see [app/channels/__init__.py](app/channels/__init__.py); `telegram.py` is a short example). Put it in `app/channels/` and use its name, or install it anywhere the services can import it and use the dotted path, e.g. `["acme_harness.sms"]`.

## Agent hooks

**Agent hooks…** in the board's **More** menu (or `GET` / `PUT /hooks`) edits one list of [Claude Code hooks](https://code.claude.com/docs/en/hooks) for every project: a shell command on `PreToolUse`, `PostToolUse`, `Stop` or `SessionStart`, with a tool matcher and a timeout. It gets the event as JSON on stdin, and exit code 2 blocks the action and shows the agent its stderr. A change applies to tasks started after it.

Hooks of the repository's own `.claude/settings.json` still run as before (not with lean context); the board's run in lean context too. Codex stories and virtual employees get none. A board hook runs in the verify command's sandbox with the same short environment (`HARNESS_VERIFY_ENV`), so it needs the Codex CLI: while hooks are enabled and the sandbox can't start, Claude runs fail before the agent does. `HARNESS_VERIFY_SANDBOX=false` (or `HARNESS_SANDBOX=false`) runs hooks unconfined.

## Security

The agent has Bash, and issue text can come from an outsider. Keep in mind:
- the worker runs in a container as an unprivileged user;
- the GitHub token (or the GitHub App private key) is used only by the harness: it is passed via `-c http.extraheader` rather than stored in `.git/config`, and is removed from the worker processes' env;
- `HARNESS_BASH_ALLOWED_COMMANDS` limits Bash to command prefixes (empty = any) and Bash runs in Claude Code's OS sandbox by default (writes only in the workspace, secret files unreadable, the model provider's key or token withheld from Bash; needs bubblewrap and socat on Linux, both in the Docker image; in a container it also needs unprivileged user namespaces and a fresh `/proc`, so compose gives the worker a seccomp profile and `systempaths=unconfined`; an Ubuntu 24.04+ host also needs `apparmor=unconfined` and the AppArmor profile in [docker/apparmor-bwrap](docker/apparmor-bwrap); if the sandbox still can't start, the board shows a warning). `HARNESS_SANDBOX=false` turns it off, and then Bash can read `.env`, `/proc/1/environ` and other processes' argv (including the git token), so do that only for trusted tasks;
- `HARNESS_ALLOWED_DOMAINS` is the one list of hosts the agent's shell can reach, for Claude and Codex alike (exact hosts or `*.example.com`; default GitHub, PyPI and npm; empty = no network). It applies under the sandbox only, and Codex enforces it through its network proxy;
- the verify command runs what the agent wrote (tests, `Makefile`, `conftest.py`), so it is sandboxed too, with `codex sandbox` (the Codex CLI is in the Docker image; install it for `make dev`). It writes only in the workspace (`.git` read-only), the shared package caches and a private `TMPDIR`; it can't read other workspaces or secret files, sees no other processes, and reaches only `HARNESS_ALLOWED_DOMAINS`. So a test suite that needs a database or another service outside the sandbox fails there: start it inside the command (loopback works). The command gets only `PATH`, `HOME`, the locale and the like; name any other variable it needs in `HARNESS_VERIFY_ENV` (JSON list). If the sandbox can't start, the run fails before the agent does. `HARNESS_VERIFY_SANDBOX=false` (or `HARNESS_SANDBOX=false`) runs the command unconfined, for trusted tasks only. `make test-sandbox` checks these boundaries against the real sandbox;
- the harness runs its own git in the workspace with hooks and `fsmonitor` off, since the agent can write to `.git`;
- `allowed_tools`, `max_turns`, `max_budget_usd` and a timeout bound each task;
- for production, isolate each task: its own container or microVM, an egress filter. You can also enable `sandbox` in `ClaudeAgentOptions`.
