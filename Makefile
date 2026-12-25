# Local development: infra (redis, postgres) in Docker, app processes on the host.
# Defaults of HARNESS_REDIS_URL / HARNESS_DATABASE_URL already point at the compose ports.
RUN = uv run --env-file .env
PORT ?= 8000

.PHONY: help sync infra migrate revision prune-index api worker beat chat dev stop test test-sandbox lint web-build web-dev web-test mcp clean-branches clean-worktrees release

help:
	@echo "make sync   git pull --rebase, then git push; stops and lists the files on conflict"
	@echo "make dev     redis + postgres, then api, worker and beat together (Ctrl-C stops them)"
	@echo "make infra   start redis and postgres only"
	@echo "make migrate bring the database schema to the latest migration (make dev runs it)"
	@echo "make revision m=\"...\"  autogenerate a migration from the models in app/db.py (review it!)"
	@echo "make prune-index  drop expired task ids from the Redis task index (one-off cleanup)"
	@echo "make api     uvicorn on :$(PORT) with reload (prints the board URL once started)"
	@echo "make worker  celery worker (threads pool: prefork+spawn does not work on macOS)"
	@echo "make beat    celery beat (orphan reaper, CI poller, issue poller)"
	@echo "make chat    Telegram bot of the virtual employees"
	@echo "make stop    stop redis and postgres"
	@echo "make test    run the test suite"
	@echo "make test-sandbox  check in Docker what a verify command can reach"
	@echo "make mcp     MCP server on stdio, a client of the API at HARNESS_API_URL (run make dev too)"
	@echo "make lint    ruff check and pyright (config in pyproject.toml)"
	@echo "make web-build  build the board (web/, Vue + Vite) into app/static/dist (needs Node 22 and pnpm)"
	@echo "make web-dev    Vite dev server for the board on :5173/board/, API proxied to :$(PORT) (run make api too)"
	@echo "make web-test   type check and unit tests of the board"
	@echo "make release [bump=major|minor|patch] [v=X.Y.Z]  tag origin/main and publish a GitHub release (default bump: minor)"

# Equalise local and remote: rebase onto origin, then push. A conflict stops the run and is reported explicitly.
sync:
	@if ! git pull --rebase --autostash; then \
		files=$$(git diff --name-only --diff-filter=U); \
		echo ""; \
		if [ -n "$$files" ]; then \
			echo "!!! SYNC CONFLICT: rebase onto origin stopped"; \
			echo "Conflicting files:"; echo "$$files" | sed 's/^/  - /'; \
			echo "Resolve them, then: git add <files> && git rebase --continue && make sync"; \
			echo "Or give up with:    git rebase --abort"; \
		else \
			echo "!!! SYNC FAILED: git pull did not complete (no file conflicts, see the error above)"; \
		fi; \
		exit 1; \
	fi
	@git push
	@echo "in sync: $$(git rev-parse --abbrev-ref HEAD) @ $$(git rev-parse --short HEAD)"

infra:
	docker compose up -d --wait redis postgres

# alembic upgrade head; a database from before Alembic is stamped at the initial revision first.
migrate:
	$(RUN) python -m app.migrate

# Compares app/db.py with the migrated database: run make migrate first, then edit the draft.
revision:
	@test -n "$(m)" || { echo 'usage: make revision m="add foo to bar"'; exit 1; }
	$(RUN) alembic revision --autogenerate -m "$(m)"

# Ids of tasks Redis already expired; new expiries clean up after themselves.
prune-index:
	$(RUN) python -m app.prune_index

# Reload watches app/ only: agents edit .py files under ./workspaces, which would restart the API
# (and cut every board stream) on each save.
# The filter repeats the board address after every (re)start; --use-colors because stdout is a pipe.
api:
	$(RUN) uvicorn app.api:app --reload --reload-dir app --port $(PORT) --use-colors 2>&1 | awk '{ print; if ($$0 ~ /Application startup complete/) print "INFO:     Board: http://localhost:$(PORT)/board"; fflush() }'

# Concurrency must be at least HARNESS_MAX_AGENTS, plus room for actions (push, PR).
worker:
	$(RUN) celery -A app.celery_app worker -l info --pool threads --concurrency 6

beat:
	$(RUN) celery -A app.celery_app beat -l info -s /tmp/celerybeat-schedule

# Telegram bot of the virtual employees (docs/employees.ru.md); not part of `make dev`.
chat:
	$(RUN) python -m app.chat

# The board is rebuilt on every start; for frontend work use make web-dev instead.
dev: infra migrate web-build
	$(MAKE) -j3 api worker beat

stop:
	docker compose stop redis postgres

test:
	uv run pytest

# What an agent's code can reach from a verify command, checked against the real sandbox: needs
# Linux, so it runs in the worker image with the worker's security options (docker-compose.yml).
SANDBOX_IMAGE ?= harness-sandbox-test
test-sandbox:
	docker build -q -t $(SANDBOX_IMAGE) .
	docker run --rm --security-opt seccomp=./docker/seccomp-worker.json --security-opt systempaths=unconfined \
		--security-opt apparmor=unconfined -v "$(CURDIR):/src:ro" $(SANDBOX_IMAGE) sh /src/docker/test-sandbox.sh

# Stdio: meant to be started by an MCP client (claude mcp add ...), not run in a terminal.
mcp:
	$(RUN) python -m app.mcp_server

lint:
	uv run ruff check .
	uv run pyright

web-build:
	cd web && pnpm install --frozen-lockfile && pnpm build

web-dev:
	cd web && pnpm install --frozen-lockfile && pnpm dev

web-test:
	cd web && pnpm install --frozen-lockfile && pnpm typecheck && pnpm test

BASE ?= origin/main

# Deletes local branches already merged into BASE (default origin/main), after fetching and pruning
# origin. Never deletes main, master or the current branch; branches checked out in a worktree are
# skipped, so a worktree is left for make clean-worktrees to handle.
clean-branches:
	@set -e; \
	git fetch --prune origin; \
	current=$$(git rev-parse --abbrev-ref HEAD); \
	branches=$$(git for-each-ref --merged "$(BASE)" --format='%(refname:short)' refs/heads \
		| grep -v -x -e main -e master -e "$$current" || true); \
	worktrees=$$(git worktree list --porcelain | sed -n 's|^branch refs/heads/||p'); \
	found=0; \
	for b in $$branches; do \
		if echo "$$worktrees" | grep -q -x -F "$$b"; then \
			echo "Skipping $$b (checked out in a worktree)"; continue; \
		fi; \
		git branch -D "$$b" || echo "Failed to delete $$b"; found=1; \
	done; \
	if [ "$$found" = 0 ]; then echo "No merged local branches to delete."; fi

# Removes linked worktrees (except the current one) whose HEAD is already merged into BASE and whose
# working tree is clean: nothing uncommitted or untracked is ever removed. Worktrees with changes are
# reported and kept.
clean-worktrees:
	@set -e; \
	git fetch --prune origin; \
	git rev-parse -q --verify "$(BASE)^{commit}" >/dev/null || { echo "No such commit: $(BASE)"; exit 1; }; \
	git worktree prune; \
	current=$$(git rev-parse --show-toplevel); \
	git worktree list --porcelain | awk '/^worktree /{n++; if (n > 1) print substr($$0,10)}' | { \
		found=0; \
		while IFS= read -r path; do \
			[ "$$path" != "$$current" ] || continue; \
			git merge-base --is-ancestor "$$(git -C "$$path" rev-parse HEAD)" "$(BASE)" || continue; \
			changes=$$(git -C "$$path" status --porcelain) || { echo "Skipped $$path (git status failed)"; continue; }; \
			if [ -n "$$changes" ]; then echo "Skipped $$path (has uncommitted or untracked files)"; continue; fi; \
			if git worktree remove "$$path"; then echo "Removed $$path"; found=1; else echo "Skipped $$path (could not remove it)"; fi; \
		done; \
		if [ "$$found" = 0 ]; then echo "No worktrees to remove."; fi; \
	}

# Tags the tip of origin/main (not the local branch) and publishes a GitHub release with notes
# generated from the merged PRs since the previous tag. Needs gh, authenticated.
bump ?= minor
release:
	@set -e; \
	git fetch -q --tags origin main; \
	last=$$(git tag --list 'v*' --sort=-v:refname | head -n1); \
	if [ -n "$(v)" ]; then next="v$(v:v%=%)"; else \
		ver=$${last:-v0.0.0}; ver=$${ver#v}; major=$${ver%%.*}; rest=$${ver#*.}; minor=$${rest%%.*}; patch=$${rest#*.}; \
		case "$(bump)" in \
			major) next="v$$((major+1)).0.0";; \
			minor) next="v$$major.$$((minor+1)).0";; \
			patch) next="v$$major.$$minor.$$((patch+1))";; \
			*) echo "bump must be major, minor or patch"; exit 1;; \
		esac; \
	fi; \
	if git rev-parse -q --verify "refs/tags/$$next" >/dev/null; then echo "$$next already exists"; exit 1; fi; \
	sha=$$(git rev-parse origin/main); \
	echo "Releasing $$next at origin/main $$(git rev-parse --short $$sha) (previous: $${last:-none})"; \
	git tag -a "$$next" -m "Release $$next" "$$sha"; \
	git push origin "refs/tags/$$next"; \
	gh release create "$$next" --verify-tag --title "$$next" --generate-notes $${last:+--notes-start-tag "$$last"}
