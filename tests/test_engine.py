import subprocess
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import event, select, update

from app import steps
from app.archive import archive_task
from app.board_api.helpers import _column, _item_out
from app.checks import poll_checks
from app.config import settings
from app.db import Artifact, HumanRequest, ItemEvent, Note, Project, Run, TaskTranscript, WorkItem, utcnow
from app.engine import COMMENT_PREFIX, Engine, EngineError
from app.execution import item_workspace, remove_item_workspace
from app.models import FailureReason
from app.runner import AgentOutcome
from app.steps import run_step
from app.workflow import load_workflows
from tests.conftest import FakeGitHub, git

HAPPY_PATH = ["plan", "implement", "sync_base", "review", "publish", "ci", "merge", "awaiting_merge"]


class CIGitHub(FakeGitHub):
    """FakeGitHub plus the Checks API; `checks` is what CI reports for any commit."""

    def __init__(self, origin):
        super().__init__(origin)
        self.checks = [
            {"id": 1, "name": "test", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}
        ]
        self.statuses: list[dict] = []
        self.pr_state: dict = {"state": "open", "merged_at": None}
        self.logs = {1: "collected 3 items\nFAILED test_hello.py::test_says_hi - AssertionError\n"}
        self.merges: list[dict] = []
        self.merge_refusal: int | None = None  # HTTP status GitHub answers the merge with
        self.base_checks: list[dict] = []  # what CI reports for the base branch
        self.reruns: list[tuple[str, int]] = []  # ("job" | "run", id)
        self.rerun_refusal: tuple[int, str] | None = None  # HTTP status and message

    async def check_runs(self, repo, ref):
        return self.base_checks if ref == "main" else self.checks

    async def commit_status(self, repo, ref):
        return {"statuses": self.statuses}

    async def job_log(self, repo, job_id):
        return self.logs[job_id]

    async def rerun_job(self, repo, job_id):
        self._rerun("job", job_id)

    async def rerun_failed_jobs(self, repo, run_id):
        self._rerun("run", run_id)

    def _rerun(self, kind, id_):
        self.reruns.append((kind, id_))
        if self.rerun_refusal:
            status, message = self.rerun_refusal
            request = httpx.Request("POST", "https://api.github.com/rerun")
            response = httpx.Response(status, json={"message": message}, request=request)
            raise httpx.HTTPStatusError("refused", request=request, response=response)

    def finish_rerun(self, conclusion, job_id=2):
        """The first check's new attempt has finished: GitHub lists it under a new job id."""
        self.checks[0].update(id=job_id, status="completed", conclusion=conclusion)
        self.logs[job_id] = self.logs[1]

    async def get_pr(self, repo, number):
        return {"number": number, **self.pr_state}

    async def merge_pr(self, repo, number, *, method, sha=None):
        self.merges.append({"number": number, "method": method, "sha": sha})
        if self.merge_refusal:
            request = httpx.Request("PUT", f"https://api.github.com/repos/{repo}/pulls/{number}/merge")
            body = {"message": "Pull Request is not mergeable"}
            response = httpx.Response(self.merge_refusal, json=body, request=request)
            raise httpx.HTTPStatusError("refused", request=request, response=response)
        self.pr_state = {"state": "closed", "merged_at": "2026-10-30T00:00:00Z"}
        return {"merged": True}


class Factory:
    """Engine with an in-process queue: `drain()` runs enqueued steps like a worker would
    and polls check states like beat would, until nothing moves any more."""

    def __init__(self, db, store, gh, runner, scheduler=None):
        self.queue: list[tuple[str, int]] = []
        self.gh, self.runner, self.store = gh, runner, store

        async def enqueue(item_id, version):
            self.queue.append((item_id, version))

        self.enqueue = enqueue
        self.cleaned: list[str] = []

        async def cleanup(item_id):
            self.cleaned.append(item_id)
            remove_item_workspace(item_id)

        self.engine = Engine(db, load_workflows(settings.workflows_dir), store, enqueue, scheduler, cleanup)
        self.db = db

    async def step(self, item_id, version):
        await run_step(
            item_id, version, engine=self.engine, store=self.store, worker_id="w1",
            runner=self.runner, github_factory=lambda _project: self.gh,
        )

    async def drain(self):
        while True:
            while self.queue:
                await self.step(*self.queue.pop(0))
            if not await poll_checks(self.engine, github_factory=lambda _project: self.gh) and not self.queue:
                return

    async def item(self, item_id) -> WorkItem:
        async with self.db.session() as s:
            return await s.get(WorkItem, item_id)

    async def open_request(self, item_id) -> HumanRequest | None:
        async with self.db.session() as s:
            return await s.scalar(
                select(HumanRequest).where(HumanRequest.item_id == item_id, HumanRequest.answer.is_(None))
            )

    async def path(self, item_id) -> list[str]:
        async with self.db.session() as s:
            rows = await s.scalars(select(ItemEvent).where(ItemEvent.item_id == item_id).order_by(ItemEvent.id))
            return [e.to_state for e in rows]

    async def set_project(self, **kw):
        async with self.db.session() as s:
            await s.execute(update(Project).where(Project.slug == "app").values(**kw))
            await s.commit()

    async def new_item(self, auto_merge=False, **kw) -> str:
        async with self.db.session() as s:
            project = await s.scalar(select(Project).where(Project.slug == "app"))
            if project is None:
                project = Project(
                    slug="app", repo="acme/app", verify_command="test -f hello.txt", auto_merge=auto_merge
                )
                s.add(project)
                await s.flush()
            item = WorkItem(project_id=project.id, kind="story", title="Add greeting",
                            body="Create hello.txt saying hi.", workflow="story", **kw)
            s.add(item)
            await s.commit()
            return item.id


class ScriptedRunner:
    """Planner and reviewer return the next verdict from `plans` / `reviews` (the last one
    repeats); implementer commits a file. Sessions and summaries are numbered per state."""

    def __init__(self, reviews=("approved",), implement_ok=True, plans=("ready",), lessons=()):
        self.verdicts = {"plan": list(plans), "review": list(reviews)}
        self.implement_ok = implement_ok
        self.lessons = list(lessons)  # notes the reflector proposes
        self.calls: list[dict] = []

    def of(self, state: str) -> list[dict]:
        return [c for c in self.calls if c["role"] == state]

    async def __call__(self, spec, *, cwd, resume, emit):
        role = spec.metadata["state"]
        n = len(self.of(role))
        self.calls.append({"role": role, "prompt": spec.prompt, "resume": resume, "spec": spec})
        session = f"{role}-{n}"
        await emit("session", {"session_id": session})
        if role in ("implement", "resolve_conflicts"):
            if not self.implement_ok:
                return AgentOutcome(session, None, True, error="max turns")
            (cwd / "hello.txt").write_text(f"hi {n}\n")
            git(cwd, "add", ".")
            git(cwd, "commit", "-m", f"greeting {n}")
            return AgentOutcome(session, f"Implemented greeting (call {n}).", False, cost_usd=1.0)
        if role == "lessons":
            output = {"summary": f"Lessons {n}", "notes": self.lessons}
            return AgentOutcome(session, "ignored", False, cost_usd=0.01, structured_output=output)
        queue = self.verdicts[role]
        verdict = queue.pop(0) if len(queue) > 1 else queue[0]
        return AgentOutcome(
            session, "ignored", False, cost_usd=0.5,
            structured_output={"verdict": verdict, "summary": f"{role.capitalize()} {n}: {verdict}, see hello.txt:1"},
        )


@pytest.fixture
def make_factory(db, store, origin):
    def make(runner):
        return Factory(db, store, CIGitHub(origin), runner)

    return make


async def test_pr_body_names_the_item_model_for_every_role(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item(model="claude-opus-5-5")

    assert await f.engine.start(item_id)
    await f.drain()

    assert {c["spec"].model for c in f.runner.calls} == {"claude-opus-5-5"}
    body = f.gh.prs[0]["body"]
    for role in ("planner", "implementer", "reviewer"):
        assert f"{role} `claude-opus-5-5`" in body


class ReportingRunner(ScriptedRunner):
    """Claude Code's `session` event names the model it really started on."""

    def __init__(self, reported):
        super().__init__()
        self.reported = reported

    async def __call__(self, spec, *, cwd, resume, emit):
        async def reporting(type_, data):
            await emit(type_, {**data, "model": self.reported} if type_ == "session" else data)

        return await super().__call__(spec, cwd=cwd, resume=resume, emit=reporting)


async def run_models(f, item_id):
    async with f.db.session() as s:
        return {r.role: r.model for r in await s.scalars(select(Run).where(Run.item_id == item_id))}


async def test_run_records_the_model_the_runtime_reported(make_factory, caplog):
    f = make_factory(ReportingRunner("claude-sonnet-5-5"))
    item_id = await f.new_item(model="claude-opus-5-5")

    assert await f.engine.start(item_id)
    await f.drain()

    assert set((await run_models(f, item_id)).values()) == {"claude-sonnet-5-5"}
    assert "reviewer asked for model claude-opus-5-5 but ran on claude-sonnet-5-5" in caplog.text
    assert "reviewer `claude-sonnet-5-5`" in f.gh.prs[0]["body"]


async def test_run_keeps_the_provider_prefix_when_the_model_matches(make_factory, caplog):
    f = make_factory(ReportingRunner("anthropic/claude-opus-5"))
    item_id = await f.new_item(model="openrouter/anthropic/claude-opus-5")

    assert await f.engine.start(item_id)
    await f.drain()

    assert set((await run_models(f, item_id)).values()) == {"openrouter/anthropic/claude-opus-5"}
    assert "asked for model" not in caplog.text


async def test_story_happy_path(make_factory, origin):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item(source={"issue": 7})

    assert await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == HAPPY_PATH
    item = await f.item(item_id)
    assert item.head_sha == git(origin, "rev-parse", item.branch).strip()
    assert item.branch == f"agent/story-{item_id[:8]}"
    assert item.pr_url == "https://gh/pull/1"
    assert set(item.sessions) == {"planner", "implementer", "reviewer"}
    pr = f.gh.prs[0]
    assert pr["head"] == item.branch and pr["base"] == "main"
    for part in ("Closes #7", "Plan 0: ready", "Implemented greeting", "Review 0: approved"):
        assert part in pr["body"]
    assert "hi 0" in git(origin, "show", f"{item.branch}:hello.txt")
    used = {c["role"]: c["spec"].model for c in f.runner.calls}
    assert all(used.values())
    async with f.db.session() as s:
        recorded = {r.role: r.model for r in await s.scalars(select(Run).where(Run.item_id == item_id))}
    assert recorded == {"planner": used["plan"], "implementer": used["implement"], "reviewer": used["review"]}
    for role, model in recorded.items():
        assert f"{role} `{model}`" in pr["body"]

    (plan,) = f.runner.of("plan")
    assert plan["spec"].disallowed_tools == ["Write", "Edit", "Bash"]
    assert plan["spec"].output_schema["properties"]["verdict"]["enum"] == ["ready", "needs_clarification", "too_big"]
    assert '<artifact name="planner">' in f.runner.of("implement")[0]["prompt"]
    (review,) = f.runner.of("review")
    verdicts = review["spec"].output_schema["properties"]["verdict"]["enum"]
    assert verdicts == ["approved", "changes_requested", "needs_human"]
    assert review["spec"].disallowed_tools == ["Write", "Edit"]
    assert review["resume"] is None  # fresh context: the reviewer did not write the code
    assert '<artifact name="implementer">' in review["prompt"] and '<artifact name="planner">' in review["prompt"]

    req = await f.open_request(item_id)
    assert req.options == ["merged", "update", "rework", "abandon"]
    assert await f.engine.answer(req.id, "merged")
    assert (await f.item(item_id)).state == "reflect"
    await f.drain()
    # It went straight through: nothing to learn from, so no reflector runs.
    assert (await f.path(item_id))[-2:] == ["reflect", "done"]
    async with f.db.session() as s:
        runs = (await s.scalars(select(Run).where(Run.item_id == item_id).order_by(Run.created_at))).all()
        assert await s.scalar(select(Artifact).where(Artifact.name == "reflect")) is None
    assert [(r.state, r.verdict, r.status) for r in runs] == [
        ("plan", "ready", "succeeded"),
        ("implement", "done", "succeeded"),
        ("review", "approved", "succeeded"),
    ]


async def test_verify_command_changed_mid_story_is_used_by_the_next_step(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    async with f.db.session() as s:
        await s.execute(update(Project).values(verify_command=None))
        await s.commit()
    assert await f.engine.start(item_id)
    await f.step(*f.queue.pop(0))  # plan

    # What PATCH /projects/{slug} does: the implement step reads the project afresh.
    async with f.db.session() as s:
        await s.execute(update(Project).values(verify_command="test -f hello.txt"))
        await s.commit()
    await f.drain()
    assert f.runner.of("implement")[0]["spec"].verify_command == "test -f hello.txt"


async def test_review_feedback_loops_back_to_the_same_implementer_session(make_factory):
    f = make_factory(ScriptedRunner(reviews=["changes_requested", "approved"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == [*HAPPY_PATH[:4], "implement", "sync_base", "review", *HAPPY_PATH[4:]]
    second_impl = f.runner.of("implement")[1]
    assert second_impl["resume"] == "implement-0"
    assert "Review 0: changes_requested" in second_impl["prompt"]
    # The resumed session already has the plan and its own summary: only the review is new.
    assert '<artifact name="planner">' not in second_impl["prompt"]
    assert '<artifact name="implementer">' not in second_impl["prompt"]
    # Nor does it need its instructions or the task again.
    assert second_impl["prompt"].startswith('You are continuing as the implementer on story "Add greeting"')
    assert "Definition of done" not in second_impl["prompt"] and "Create hello.txt" not in second_impl["prompt"]
    assert second_impl["spec"].lean_context is False


class LongSessions(ScriptedRunner):
    """Every implementer session reads `tokens` of context on its last request."""

    def __init__(self, tokens, **kw):
        super().__init__(**kw)
        self.tokens = tokens

    async def __call__(self, spec, *, cwd, resume, emit):
        out = await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)
        if spec.metadata["state"] == "implement":
            await emit("context", {"tokens": self.tokens})
            await emit("tool_result", {"tool_use_id": "t", "is_error": True, "content": "refused"})
            out.usage = {"input_tokens": 5, "cache_read_tokens": 9000, "cache_write_tokens": 700, "output_tokens": 300}
        return out


async def test_a_large_implementer_session_is_not_resumed(make_factory, monkeypatch):
    monkeypatch.setattr(settings, "resume_max_context_tokens", 60_000)
    f = make_factory(LongSessions(80_000, reviews=["changes_requested", "approved"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    second = f.runner.of("implement")[1]
    assert second["resume"] is None  # a fresh session, carried by all the artifacts
    for part in ("Definition of done", '<artifact name="planner">', "Review 0: changes_requested"):
        assert part in second["prompt"]
    async with f.db.session() as s:
        run = await s.scalar(select(Run).where(Run.item_id == item_id, Run.state == "implement"))
    assert (run.context_tokens, run.failed_tools, run.cache_read_tokens, run.output_tokens) == (80_000, 1, 9000, 300)


async def test_a_small_implementer_session_is_resumed(make_factory, monkeypatch):
    monkeypatch.setattr(settings, "resume_max_context_tokens", 60_000)
    f = make_factory(LongSessions(40_000, reviews=["changes_requested", "approved"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert f.runner.of("implement")[1]["resume"] == "implement-0"


async def test_agents_see_their_limits_and_report_harness_issues(make_factory):
    class ReportingRunner(ScriptedRunner):
        async def __call__(self, spec, *, cwd, resume, emit):
            out = await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)
            if spec.metadata["state"] == "implement" and out.structured_output is None:
                out.structured_output = {
                    "summary": out.result, "harness_issues": ["  gh token refused when fetching  ", "", 7],
                }
            return out

    f = make_factory(ReportingRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    (plan,), (impl,), (review,) = f.runner.of("plan"), f.runner.of("implement"), f.runner.of("review")
    turns = f"up to {settings.default_max_turns} turns and ${settings.default_max_budget_usd:.2f}"
    assert turns in impl["prompt"] and "continues this session in a new run" in impl["prompt"]
    assert turns in review["prompt"] and "the run fails and a person takes over" in review["prompt"]
    # Every agent may report harness problems; only verdict roles propose notes.
    assert "harness_issues" in impl["spec"].output_schema["properties"]
    assert "verdict" not in impl["spec"].output_schema["properties"]
    assert "notes" not in impl["spec"].output_schema["properties"]
    assert "harness_issues" in plan["spec"].output_schema["properties"]
    # The issue is kept for a person, not shown to the reviewer.
    assert "gh token refused" not in review["prompt"] and '<artifact name="implementer">' in review["prompt"]
    async with f.db.session() as s:
        issues = list(await s.scalars(select(Artifact).where(Artifact.name == steps.HARNESS_ISSUES)))
        implementer = await s.scalar(select(Artifact).where(Artifact.name == "implementer"))
    assert [a.content for a in issues] == ["implementer:\n- gh token refused when fetching"]
    assert implementer.content == "Implemented greeting (call 0)."


def test_limits_note_omits_money_that_is_not_kept():
    st = load_workflows(settings.workflows_dir)["story"].states["plan"]
    note = steps.limits_note(st, "plan", 30, None)
    assert "up to 30 turns." in note and "$" not in note and "money" not in note


async def test_project_memory_reaches_fresh_prompts_and_agents_propose_notes(make_factory):
    class NotingRunner(ScriptedRunner):
        async def __call__(self, spec, *, cwd, resume, emit):
            out = await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)
            if spec.metadata["state"] == "review":
                out.structured_output["notes"] = [
                    {"title": "Greetings end with a newline", "content": "CI diffs hello.txt.", "tags": ["CI", "ci"]},
                    {"title": "", "content": "no title"},
                    "junk",
                ]
            return out

    f = make_factory(NotingRunner(reviews=["changes_requested", "approved"]))
    item_id = await f.new_item()
    async with f.db.session() as s:
        project_id = (await s.get(WorkItem, item_id)).project_id
        s.add_all([
            Note(project_id=project_id, title="Use uv", content="Never pip install.", tags=["python"],
                 created_by="user"),
            Note(project_id=project_id, title="Unvetted idea", content="?", status="proposed",
                 created_by="agent:planner"),
        ])
        await s.commit()
    await f.engine.start(item_id)
    await f.drain()

    plan = f.runner.of("plan")[0]
    assert '<note title="Use uv" tags="python">\nNever pip install.\n</note>' in plan["prompt"]
    assert "Unvetted idea" not in plan["prompt"]  # proposed notes wait for a person
    assert plan["spec"].output_schema["properties"]["notes"]["maxItems"] == 3
    assert all("<project_memory>" in r["prompt"] for r in f.runner.of("review"))  # fresh every time
    first, second = f.runner.of("implement")
    assert "<project_memory>" in first["prompt"] and "<project_memory>" not in second["prompt"]  # resumed

    async with f.db.session() as s:
        proposed = (await s.scalars(select(Note).where(Note.created_by == "agent:reviewer"))).all()
    # Both review rounds proposed it; the repeat and the malformed entries are dropped.
    assert [(n.title, n.tags, n.status, n.source_item_id) for n in proposed] == [
        ("Greetings end with a newline", ["ci"], "proposed", item_id)
    ]


async def test_the_reviewer_gets_the_change_in_its_prompt_and_the_planner_no_shell(make_factory):
    f = make_factory(ScriptedRunner(reviews=["changes_requested", "approved"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    plan = f.runner.of("plan")[0]
    assert "Bash" in plan["spec"].disallowed_tools and "<change" not in plan["prompt"]
    first, second = (r["prompt"] for r in f.runner.of("review"))
    assert '<change base="origin/main">' in first
    assert "greeting 0" in first and "hello.txt" in first and "+hi 0" in first
    assert "+hi 1" in second and "+hi 0" not in second  # the diff as it stands at each review


async def test_a_large_change_is_cut_with_a_pointer_to_the_rest(make_factory, monkeypatch):
    monkeypatch.setattr(steps, "DIFF_LIMIT", 20)
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    review = f.runner.of("review")[0]["prompt"]
    assert "[diff cut at 20 of" in review and "git diff origin/main...HEAD -- <file>" in review


async def test_lean_story_starts_each_visit_afresh(make_factory):
    f = make_factory(ScriptedRunner(reviews=["changes_requested", "approved"]))
    item_id = await f.new_item(lean_context=True)
    await f.engine.start(item_id)
    await f.drain()

    first, second = f.runner.of("implement")
    assert first["spec"].lean_context and second["spec"].lean_context
    assert second["resume"] is None  # a new session, carried by the artifacts instead
    for part in ('<artifact name="planner">', '<artifact name="implementer">', "Review 0: changes_requested"):
        assert part in second["prompt"]


async def test_endless_review_ping_pong_is_cut_off_and_escalated(make_factory):
    f = make_factory(ScriptedRunner(reviews=["changes_requested"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    path = await f.path(item_id)
    assert path.count("implement") == 4 and path[-1] == "needs_human"
    req = await f.open_request(item_id)
    assert req.state == "needs_human"

    await f.engine.answer(req.id, "abandon", comment="not worth it")
    assert (await f.item(item_id)).state == "cancelled"


async def test_retry_after_the_loop_limit_gives_the_step_a_fresh_budget(make_factory):
    f = make_factory(ScriptedRunner(reviews=["changes_requested"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "needs_human"

    await f.engine.answer((await f.open_request(item_id)).id, "retry", comment="lock refreshed")
    assert (await f.item(item_id)).state == "implement"
    await f.drain()
    path = await f.path(item_id)
    assert path.count("implement") == 8 and path[-1] == "needs_human"


async def test_agent_failure_escalates_with_the_error(make_factory):
    f = make_factory(ScriptedRunner(implement_ok=False))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "needs_human"
    async with f.db.session() as s:
        errors = (await s.scalars(select(Artifact.content).where(Artifact.name == "error"))).all()
    assert any("max turns" in e for e in errors)

    req = await f.open_request(item_id)
    f.runner.implement_ok = True
    await f.engine.answer(req.id, "retry", comment="try a smaller change")
    await f.drain()
    assert (await f.item(item_id)).state == "awaiting_merge"
    assert "try a smaller change" in f.runner.of("implement")[-1]["prompt"]


class WorkerDies(BaseException):
    """Kills the step like an OOM would: nothing in the harness catches it."""


class DiesMidImplement(ScriptedRunner):
    """The first `deaths` implement runs start a session and then lose their worker."""

    def __init__(self, deaths=1, **kw):
        super().__init__(**kw)
        self.deaths = deaths

    async def __call__(self, spec, *, cwd, resume, emit):
        if spec.metadata["state"] == "implement" and self.deaths:
            self.deaths -= 1
            n = len(self.of("implement"))
            self.calls.append({"role": "implement", "prompt": spec.prompt, "resume": resume, "spec": spec})
            await emit("session", {"session_id": f"implement-cut-{n}"})
            raise WorkerDies
        return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)


async def die_and_redeliver(f, item_id):
    with pytest.raises(WorkerDies):
        await f.drain()
    for key in await f.store.r.keys("harness:task:*:lease"):
        await f.store.r.delete(key)  # the lease runs out
    await f.step(item_id, (await f.item(item_id)).version)  # Celery redelivers the step


async def test_a_lost_worker_restarts_the_step_resuming_its_session(make_factory):
    f = make_factory(DiesMidImplement())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await die_and_redeliver(f, item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "awaiting_merge"
    assert await f.path(item_id) == HAPPY_PATH
    cut, resumed = f.runner.of("implement")
    assert resumed["resume"] == "implement-cut-0" and resumed["prompt"] == steps.CONTINUE
    async with f.db.session() as s:
        runs = (await s.scalars(select(Run).where(Run.item_id == item_id))).all()
    assert [r.state for r in runs] == ["plan", "implement", "review"]  # the cut run doesn't count


async def test_workers_dying_too_often_end_the_step_with_restart_limit(make_factory, monkeypatch):
    monkeypatch.setattr(settings, "restart_limit", 1)
    f = make_factory(DiesMidImplement(deaths=2))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await die_and_redeliver(f, item_id)
    await die_and_redeliver(f, item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "needs_human"
    assert [c["resume"] for c in f.runner.of("implement")] == [None, "implement-cut-0"]
    async with f.db.session() as s:
        run = await s.scalar(select(Run).where(Run.item_id == item_id, Run.state == "implement"))
        error = await s.scalar(select(Artifact.content).where(Artifact.name == "error"))
    assert run.verdict == "restart_limit" and "worker died 2 times" in error


class OutOfTurnsOnce(ScriptedRunner):
    async def __call__(self, spec, *, cwd, resume, emit):
        if spec.metadata["state"] == "implement" and not self.of("implement"):
            self.calls.append({"role": "implement", "prompt": spec.prompt, "resume": resume, "spec": spec})
            await emit("session", {"session_id": "implement-long"})
            return AgentOutcome("implement-long", None, True, error="error_max_turns", failure=FailureReason.turn_limit)
        return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)


async def test_implementer_out_of_turns_continues_its_session(make_factory):
    f = make_factory(OutOfTurnsOnce())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "awaiting_merge"
    assert (await f.path(item_id))[:3] == ["plan", "implement", "implement"]
    assert f.runner.of("implement")[1]["resume"] == "implement-long"
    async with f.db.session() as s:
        verdicts = (await s.scalars(select(Run.verdict).where(Run.state == "implement").order_by(Run.version))).all()
    assert verdicts == ["turn_limit", "done"]


async def test_a_session_cut_by_the_turn_limit_continues_however_large(make_factory, monkeypatch):
    class LargeOutOfTurns(OutOfTurnsOnce):
        async def __call__(self, spec, *, cwd, resume, emit):
            await emit("context", {"tokens": 150_000})
            return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)

    monkeypatch.setattr(settings, "resume_max_context_tokens", 60_000)
    f = make_factory(LargeOutOfTurns())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert f.runner.of("implement")[1]["resume"] == "implement-long"


async def test_lean_story_still_continues_a_session_cut_by_the_turn_limit(make_factory):
    f = make_factory(OutOfTurnsOnce())
    item_id = await f.new_item(lean_context=True)
    await f.engine.start(item_id)
    await f.drain()

    assert f.runner.of("implement")[1]["resume"] == "implement-long"


async def test_duplicate_and_stale_steps_are_no_ops(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    (step,) = f.queue
    f.queue.clear()

    await f.step(*step)
    await f.step(*step)  # redelivered message: the item has moved on
    assert len(f.runner.calls) == 1
    assert await f.path(item_id) == ["plan", "implement"]

    assert not await f.engine.advance(item_id, step[1], "done")  # stale verdict


async def test_finished_runs_are_archived_once(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    async with f.db.session() as s:
        runs = (await s.scalars(select(Run).where(Run.item_id == item_id))).all()
        transcripts = {t.task_id: t for t in await s.scalars(select(TaskTranscript))}
    assert len(runs) == 3 and set(transcripts) == {r.task_id for r in runs}
    for run in runs:
        t = transcripts[run.task_id]
        assert t.run_id == run.id and t.task["status"] == run.status == "succeeded"
        assert t.events[0] == {"id": t.events[0]["id"], "type": "status", "data": {"status": "queued"}}
        assert t.events[-1]["data"] == {"status": "succeeded"}
        assert any(e["type"] == "session" for e in t.events)

    # A redelivered step after a crash between finish and archive: same run, no second row.
    assert not await archive_task(f.db, f.store, runs[0].task_id, runs[0].id)
    async with f.db.session() as s:
        assert len((await s.scalars(select(TaskTranscript))).all()) == 3


async def test_a_failed_archive_does_not_hold_up_the_item(make_factory, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("postgres is down")

    monkeypatch.setattr(steps, "archive_task", broken)
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "awaiting_merge"
    async with f.db.session() as s:
        assert (await s.scalars(select(TaskTranscript))).all() == []


async def test_cancel_supersedes_the_open_request(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    req = await f.open_request(item_id)

    assert await f.engine.cancel(item_id)
    assert (await f.item(item_id)).state == "cancelled"
    with pytest.raises(EngineError, match="already answered"):
        await f.engine.answer(req.id, "merged")
    assert not await f.engine.cancel(item_id)


async def test_delete_removes_a_cancelled_item_with_its_history(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    child_id = await f.new_item()
    async with f.db.session() as s:
        await s.execute(update(WorkItem).where(WorkItem.id == child_id).values(parent_id=item_id))
        await s.commit()
    await f.engine.start(item_id)
    await f.drain()
    await f.open_request(item_id)
    with pytest.raises(EngineError, match="only backlog, failed or cancelled"):
        await f.engine.delete(item_id)
    async with f.db.session() as s:
        run = (await s.scalars(select(Run).where(Run.item_id == item_id))).first()
        s.add(TaskTranscript(task_id="t1", run_id=run.id, task={}, events=[]))
        await s.commit()

    assert await f.engine.cancel(item_id)
    await f.engine.delete(item_id)

    async with f.db.session() as s:
        assert await s.get(WorkItem, item_id) is None
        for model in (Run, Artifact, HumanRequest, ItemEvent):
            assert (await s.scalars(select(model).where(model.item_id == item_id))).all() == []
        assert (await s.scalars(select(TaskTranscript))).all() == []
        assert (await s.get(WorkItem, child_id)).parent_id is None
    with pytest.raises(EngineError, match="not found"):
        await f.engine.delete(item_id)


async def test_delete_removes_a_backlog_item(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.delete(item_id)
    async with f.db.session() as s:
        assert await s.get(WorkItem, item_id) is None


async def test_start_twice_and_bad_answers(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    with pytest.raises(EngineError, match="already in state"):
        await f.engine.start(item_id)
    await f.drain()
    req = await f.open_request(item_id)
    with pytest.raises(EngineError, match="one of"):
        await f.engine.answer(req.id, "yolo")


async def test_reconcile_requeues_a_lost_step_once(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    f.queue.clear()  # the enqueue was lost

    assert await f.engine.reconcile() == []  # too fresh to call it lost
    async with f.db.session() as s:
        old = utcnow() - timedelta(seconds=settings.step_stale_seconds + 1)
        await s.execute(update(WorkItem).where(WorkItem.id == item_id).values(updated_at=old))
        await s.commit()
    assert await f.engine.reconcile() == [item_id]
    assert await f.engine.reconcile() == []  # not again within the stale period
    await f.drain()
    assert (await f.item(item_id)).state == "awaiting_merge"


async def test_red_ci_sends_the_story_back_with_the_failing_log(make_factory, origin):
    f = make_factory(ScriptedRunner())
    f.gh.checks[0]["conclusion"] = "failure"
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    f.gh.finish_rerun("failure")
    # Run until CI has sent the story back, but not the fix itself yet.
    while (await f.path(item_id))[-2:] != ["ci", "implement"]:
        if f.queue:
            await f.step(*f.queue.pop(0))
        else:
            assert await poll_checks(f.engine, github_factory=lambda _project: f.gh)

    assert await f.path(item_id) == ["plan", "implement", "sync_base", "review", "publish", "ci", "implement"]
    f.gh.checks[0]["conclusion"] = "success"  # the fix works
    await f.drain()

    assert (await f.item(item_id)).state == "awaiting_merge"
    fix = f.runner.of("implement")[1]
    assert fix["resume"] == "implement-0"
    assert "FAILED test_hello.py::test_says_hi" in fix["prompt"] and "test: failure" in fix["prompt"]
    assert len(f.gh.prs) == 1  # the fix updated the same PR
    later = f.runner.of("review")[1]["prompt"]
    assert "CI failed" in later  # the reviewer of the fix still sees why it was needed


async def in_ci(f, conclusion="failure", **kw) -> str:
    """A story whose CI has finished with `conclusion`, polled once."""
    f.gh.checks[0]["conclusion"] = conclusion
    item_id = await f.new_item(**kw)
    await f.engine.start(item_id)
    await f.drain()
    return item_id


async def poll(f) -> list[tuple[str, str]]:
    return await poll_checks(f.engine, github_factory=lambda _project: f.gh)


async def artifact(f, name) -> str:
    async with f.db.session() as s:
        query = select(Artifact.content).where(Artifact.name == name).order_by(Artifact.created_at.desc())
        return (await s.scalars(query)).first() or ""


async def test_cancelled_job_is_rerun_once_and_the_story_goes_on(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await in_ci(f, "cancelled")
    assert (await f.item(item_id)).state == "ci"
    assert await poll(f) == []  # GitHub still reports the old result: neither a verdict nor a second rerun
    current, f.gh.checks = f.gh.checks, []
    assert await poll(f) == []  # the new attempt isn't listed yet: neither `passed` nor `no_checks`
    f.gh.checks = [{**current[0], "id": 9, "name": "lint", "conclusion": "success"}]
    assert await poll(f) == []
    f.gh.checks = current
    assert f.gh.reruns == [("job", 1)]

    f.gh.finish_rerun("success")
    assert await poll(f) == [(item_id, "passed")]
    assert (await f.item(item_id)).state == "merge"
    assert len(f.runner.of("implement")) == 1


async def test_second_failure_of_a_commit_goes_to_the_implementer_and_a_new_commit_gets_its_own_rerun(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await in_ci(f)
    f.gh.finish_rerun("failure")
    await f.drain()  # failed → implement → ... → ci with a new commit, whose failure is rerun

    assert (await f.path(item_id)).count("implement") == 2
    assert (await f.item(item_id)).state == "ci"
    assert f.gh.reruns == [("job", 1), ("job", 2)]
    assert all("ci_rerun" not in c["prompt"] and "head_sha" not in c["prompt"] for c in f.runner.calls)
    assert await artifact(f, "ci_rerun")


async def test_failure_goes_to_the_implementer_when_the_rerun_is_not_permitted(make_factory, caplog):
    f = make_factory(ScriptedRunner())
    f.gh.rerun_refusal = (403, "Resource not accessible by integration")
    f.gh.checks[0]["conclusion"] = "failure"
    item_id = await f.new_item()
    await f.engine.start(item_id)
    while (await f.item(item_id)).state != "ci":
        await f.step(*f.queue.pop(0))
    assert await poll(f) == [(item_id, "failed")]
    assert "could not rerun CI jobs" in caplog.text

    # Back in ci with the same commit: the old result counts, it was never rerun.
    async with f.db.session() as s:
        await s.execute(update(WorkItem).where(WorkItem.id == item_id).values(state="ci"))
        await s.commit()
    assert await poll(f) == [(item_id, "failed")]
    assert len(f.gh.reruns) == 1


async def test_rerun_is_asked_for_again_when_the_workflow_run_was_still_going(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.rerun_refusal = (403, "This workflow is already running")
    item_id = await in_ci(f)
    assert (await f.item(item_id)).state == "ci"
    f.gh.rerun_refusal = None
    assert await poll(f) == [] and await poll(f) == []
    assert f.gh.reruns == [("job", 1), ("job", 1)]
    f.gh.finish_rerun("failure")
    assert await poll(f) == [(item_id, "failed")]


async def test_failed_jobs_of_one_workflow_run_are_rerun_together(make_factory):
    f = make_factory(ScriptedRunner())
    url = "https://github.com/acme/app/actions/runs/{}/job/{}"
    base = f.gh.checks[0] | {"conclusion": "failure"}
    f.gh.checks = [
        {**base, "id": i, "name": f"job{i}", "details_url": url.format(run, i)}
        for i, run in ((1, 70), (2, 70), (3, 71))
    ]
    await in_ci(f)
    assert f.gh.reruns == [("run", 70), ("job", 3)]


async def test_no_verdict_until_every_check_has_finished(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.checks.append({**f.gh.checks[0], "id": 5, "name": "slow", "status": "in_progress", "conclusion": None})
    item_id = await in_ci(f)
    assert (await f.item(item_id)).state == "ci" and f.gh.reruns == []


async def test_action_required_goes_to_a_person_without_a_rerun(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await in_ci(f, "action_required")
    assert (await f.item(item_id)).state == "needs_human"
    assert f.gh.reruns == [] and len(f.runner.of("implement")) == 1
    assert "needs a person to act on GitHub: test" in await artifact(f, "ci")


async def test_failure_that_the_base_has_too_goes_to_a_person(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.checks[0]["details_url"] = "https://gh/head"
    f.gh.base_checks = [{**f.gh.checks[0], "id": 50, "conclusion": "failure", "details_url": "https://gh/base"}]
    item_id = await in_ci(f)
    assert (await f.item(item_id)).state == "needs_human"
    assert f.gh.reruns == [] and len(f.runner.of("implement")) == 1
    report = await artifact(f, "ci")
    assert "test: failure" in report and "https://gh/head" in report and "https://gh/base" in report


async def test_failure_partly_on_the_base_goes_to_the_implementer_marked(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.base_checks = [{**f.gh.checks[0], "id": 50, "conclusion": "failure"}]
    f.gh.checks.append({**f.gh.checks[0], "id": 5, "name": "lint", "conclusion": "failure"})
    f.gh.logs[5] = "E501"
    f.gh.checks[0]["conclusion"] = "failure"
    item_id = await f.new_item()
    await f.engine.start(item_id)
    while (await f.item(item_id)).state != "ci":
        await f.step(*f.queue.pop(0))
    assert await poll(f) == [(item_id, "failed")]
    test, lint = (await artifact(f, "ci")).split("### lint")
    assert "Also fails on the base branch" in test and "Also fails" not in lint
    assert f.gh.reruns == []


async def test_unfinished_base_check_does_not_count_as_failing(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.base_checks = [{**f.gh.checks[0], "id": 50, "status": "in_progress", "conclusion": None}]
    item_id = await in_ci(f)
    assert (await f.item(item_id)).state == "ci" and f.gh.reruns == [("job", 1)]


async def test_ci_waits_for_pending_checks_and_times_out(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.checks[0].update(status="in_progress", conclusion=None)
    f.gh.statuses = [{"context": "legacy-ci", "state": "success"}]
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "ci"  # still pending

    async with f.db.session() as s:
        old = utcnow() - timedelta(seconds=3601)
        await s.execute(update(WorkItem).where(WorkItem.id == item_id).values(updated_at=old))
        await s.commit()
    await f.drain()
    assert (await f.item(item_id)).state == "needs_human"


async def test_legacy_status_failure_and_no_checks(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.checks = []
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "ci"  # nothing reported yet, within grace

    f.gh.statuses = [{"context": "jenkins", "state": "failure", "description": "build broke"}]
    await f.drain()
    async with f.db.session() as s:
        ci = (await s.scalars(select(Artifact.content).where(Artifact.name == "ci"))).all()
    assert "jenkins: failure" in ci[0] and "build broke" in ci[0]
    assert f.gh.reruns == []  # not a GitHub Actions job


async def test_planner_questions_go_to_a_person_and_back(make_factory):
    f = make_factory(ScriptedRunner(plans=["needs_clarification", "ready"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == ["plan", "clarify"]
    req = await f.open_request(item_id)
    assert req.options == ["answered", "abandon"]
    with pytest.raises(EngineError, match="needs a comment"):  # a run with nothing new would cost money
        await f.engine.answer(req.id, "answered", comment="  ")
    assert (await f.item(item_id)).state == "clarify"
    await f.engine.answer(req.id, "answered", comment="Lowercase, no punctuation.")
    await f.drain()

    assert (await f.item(item_id)).state == "awaiting_merge"
    replan = f.runner.of("plan")[1]
    assert replan["resume"] == "plan-0"  # the planner continues with its own questions in context
    assert "Lowercase, no punctuation." in replan["prompt"]
    assert "Plan 1: ready" in f.runner.of("implement")[0]["prompt"]


async def test_too_big_story_is_escalated_and_can_be_replanned(make_factory):
    f = make_factory(ScriptedRunner(plans=["too_big", "ready"]))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == ["plan", "needs_human"]
    assert f.runner.of("implement") == []
    req = await f.open_request(item_id)
    await f.engine.answer(req.id, "replan", comment="Only the greeting file, skip the rest.")
    await f.drain()
    assert (await f.item(item_id)).state == "awaiting_merge"


def land_on_main(origin, tmp_path, filename, content, name="other"):
    """Another story's PR gets merged: a commit lands on origin/main."""
    clone = tmp_path / f"land-{name}"
    if not clone.exists():
        git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(clone, "pull", "-q", "origin", "main")
    (clone / filename).write_text(content)
    git(clone, "add", ".")
    git(clone, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"{name}: {filename}")
    git(clone, "push", "-q", "origin", "main")


class ConflictingMerge(ScriptedRunner):
    """While the first implement run works, another story changes the same file on main."""

    def __init__(self, origin, tmp_path, **kw):
        super().__init__(**kw)
        self.origin, self.tmp_path = origin, tmp_path

    async def __call__(self, spec, *, cwd, resume, emit):
        out = await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)
        if spec.metadata["state"] == "implement" and len(self.of("implement")) == 1:
            land_on_main(self.origin, self.tmp_path, "hello.txt", "HELLO from main\n")
            land_on_main(self.origin, self.tmp_path, "other.txt", "unrelated\n")
        return out


async def test_sync_base_hands_merge_conflicts_to_the_implementer(make_factory, origin, tmp_path):
    f = make_factory(ConflictingMerge(origin, tmp_path))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == [*HAPPY_PATH[:3], "resolve_conflicts", "sync_base", *HAPPY_PATH[3:]]
    resolve = f.runner.of("resolve_conflicts")[0]
    assert resolve["resume"] == "implement-0"
    assert resolve["spec"].metadata["state"] == "resolve_conflicts"
    assert resolve["prompt"].startswith("You are continuing as the implementer")  # its session knows the rest
    assert "conflicts in:\n- hello.txt" in resolve["prompt"] and "Do not abort the merge" in resolve["prompt"]

    branch = (await f.item(item_id)).branch
    assert git(origin, "show", f"{branch}:hello.txt") == "hi 0\n"  # the implementer's resolution
    assert git(origin, "show", f"{branch}:other.txt") == "unrelated\n"  # main's work came along
    assert git(origin, "log", "--merges", "--format=%s", branch).strip()  # concluded as a merge commit
    # The PR now merges cleanly: main is an ancestor of the branch.
    assert subprocess.run(["git", "merge-base", "--is-ancestor", "main", branch], cwd=origin).returncode == 0


async def test_update_brings_an_open_pr_up_to_date(make_factory, origin, tmp_path):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    land_on_main(origin, tmp_path, "docs.md", "# docs\n")

    req = await f.open_request(item_id)
    await f.engine.answer(req.id, "update")
    await f.drain()

    tail = ["awaiting_merge", "sync_base", "review", "publish", "ci", "merge", "awaiting_merge"]
    assert (await f.path(item_id))[-7:] == tail
    assert len(f.runner.of("implement")) == 1  # a clean merge needs no agent to fix anything
    branch = (await f.item(item_id)).branch
    assert git(origin, "show", f"{branch}:docs.md") == "# docs\n"
    async with f.db.session() as s:
        report = (await s.scalars(select(Artifact.content).where(Artifact.name == "sync_base"))).all()
    assert report[0] == "Up to date with origin/main." and report[-1].startswith("Merged origin/main cleanly")


async def test_sync_base_does_not_commit_unresolved_conflicts(make_factory, origin, tmp_path):
    class LeavesMarkers(ConflictingMerge):
        async def __call__(self, spec, *, cwd, resume, emit):
            if spec.metadata["state"] == "resolve_conflicts" and not self.of("resolve_conflicts"):
                self.calls.append({"role": "resolve_conflicts", "prompt": spec.prompt, "resume": resume, "spec": spec})
                return AgentOutcome("resolve-0", "gave up", False)  # merge still in progress
            return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)

    f = make_factory(LeavesMarkers(origin, tmp_path))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    path = await f.path(item_id)
    assert path[:6] == ["plan", "implement", "sync_base", "resolve_conflicts", "sync_base", "resolve_conflicts"]
    async with f.db.session() as s:
        reports = (await s.scalars(select(Artifact.content).where(Artifact.name == "sync_base"))).all()
    assert reports[1].startswith("The merge of origin/main still has conflicts")
    assert "<<<<<<<" not in git(origin, "show", f"{(await f.item(item_id)).branch}:hello.txt")


async def test_conflicts_nobody_resolves_escalate_without_using_implement_visits(make_factory, origin, tmp_path):
    class NeverResolves(ConflictingMerge):
        async def __call__(self, spec, *, cwd, resume, emit):
            if spec.metadata["state"] == "resolve_conflicts":
                self.calls.append({"role": "resolve_conflicts", "prompt": spec.prompt, "resume": resume, "spec": spec})
                return AgentOutcome("resolve", "gave up", False)
            return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)

    f = make_factory(NeverResolves(origin, tmp_path))
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "needs_human"
    assert len(f.runner.of("resolve_conflicts")) == 3
    assert len(f.runner.of("implement")) == 1


async def to_awaiting_merge_after_refusal(f) -> str:
    """An automerge story whose merge GitHub refused: its PR waits in awaiting_merge."""
    f.gh.merge_refusal = 405
    item_id = await f.new_item(auto_merge=True)
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "awaiting_merge"
    return item_id


async def test_automerge_sends_a_conflicting_pr_back_to_in_progress(make_factory, origin, tmp_path):
    f = make_factory(ScriptedRunner())
    item_id = await to_awaiting_merge_after_refusal(f)
    land_on_main(origin, tmp_path, "hello.txt", "HELLO from main\n")
    f.gh.pr_state["mergeable"] = False
    f.gh.merge_refusal = None

    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh) == [(item_id, "update")]

    item = await f.item(item_id)
    assert item.state == "sync_base" and _column(f.engine, item) == "working"
    assert await f.open_request(item_id) is None
    assert (await steps.latest_artifacts(f.engine, item_id))["merge"] == "PR #1 conflicts with main."

    await f.drain()

    tail = ["awaiting_merge", "sync_base", "resolve_conflicts", "sync_base", "review", "publish", "ci", "merge"]
    # A merge conflict is nobody's mistake: no lessons to look for.
    assert (await f.path(item_id))[-10:] == [*tail, "reflect", "done"]
    assert f.runner.of("resolve_conflicts")[0]["resume"] == "implement-0"
    assert len(f.gh.merges) == 2


@pytest.mark.parametrize("auto_merge, mergeable", [(False, False), (True, None), (True, True)])
async def test_pr_keeps_waiting_unless_automerge_sees_a_conflict(make_factory, origin, auto_merge, mergeable):
    f = make_factory(ScriptedRunner())
    f.gh.merge_refusal = 405
    item_id = await f.new_item(auto_merge=auto_merge)
    await f.engine.start(item_id)
    await f.drain()
    f.gh.pr_state["mergeable"] = mergeable

    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh) == []
    assert (await f.item(item_id)).state == "awaiting_merge"
    assert (await f.open_request(item_id)) is not None


async def test_merged_pr_wins_over_a_stale_conflict_report(make_factory, origin):
    f = make_factory(ScriptedRunner())
    item_id = await to_awaiting_merge_after_refusal(f)
    f.gh.pr_state = {"state": "closed", "merged_at": "2026-10-29T10:00:00Z", "mergeable": False}

    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh) == [(item_id, "merged")]


async def test_conflict_github_keeps_reporting_stops_at_a_human(make_factory, origin):
    """The local merge is clean, so no agent step's limit would ever end this loop."""
    f = make_factory(ScriptedRunner())
    item_id = await to_awaiting_merge_after_refusal(f)
    f.gh.pr_state["mergeable"] = False

    await f.drain()

    assert (await f.item(item_id)).state == "needs_human"
    assert (await f.path(item_id)).count("sync_base") == 8
    assert not f.runner.of("resolve_conflicts")


async def test_merged_pr_moves_the_story_to_done_by_itself(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "awaiting_merge"  # PR still open: keeps waiting

    f.gh.pr_state = {"state": "closed", "merged_at": "2026-10-29T10:00:00Z"}
    await f.drain()
    assert (await f.item(item_id)).state == "done"
    assert await f.open_request(item_id) is None


async def test_pr_closed_without_merge_abandons_the_story(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    f.gh.pr_state = {"state": "closed", "merged_at": None}
    await f.drain()
    assert (await f.item(item_id)).state == "cancelled"


async def test_workspace_is_removed_once_the_story_is_merged(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert item_workspace(item_id).is_dir()
    assert f.cleaned == []

    f.gh.pr_state = {"state": "closed", "merged_at": "2026-10-29T10:00:00Z"}
    await f.drain()
    assert (await f.item(item_id)).state == "done"
    assert f.cleaned == [item_id]
    assert not item_workspace(item_id).exists()


async def test_workspace_is_kept_when_the_story_is_cancelled_so_it_can_be_reopened(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.engine.cancel(item_id)
    assert f.cleaned == []
    assert item_workspace(item_id).is_dir()


async def test_failing_cleanup_does_not_block_the_transition(make_factory):
    f = make_factory(ScriptedRunner())

    async def broken(item_id):
        raise ConnectionError("broker is down")

    f.engine.cleanup = broken
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    f.gh.pr_state = {"state": "closed", "merged_at": "2026-10-29T10:00:00Z"}
    await f.drain()
    assert (await f.item(item_id)).state == "done"


async def test_is_succeeded_tells_merged_stories_from_the_rest(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    assert not await f.engine.is_succeeded(item_id)
    await f.engine.start(item_id)
    await f.drain()
    assert not await f.engine.is_succeeded(item_id)
    f.gh.pr_state = {"state": "closed", "merged_at": "2026-10-29T10:00:00Z"}
    await f.drain()
    assert await f.engine.is_succeeded(item_id)
    assert not await f.engine.is_succeeded("missing")


def test_removing_a_missing_workspace_is_a_no_op():
    assert remove_item_workspace("nope") is False


async def test_poll_checks_can_be_limited_to_some_items(make_factory):
    f = make_factory(ScriptedRunner())
    f.gh.checks[0].update(status="in_progress", conclusion=None)
    a = await f.new_item()
    async with f.db.session() as s:
        b = WorkItem(project_id=(await s.get(WorkItem, a)).project_id, kind="story", title="Other",
                     body="Create hello.txt saying hi.", workflow="story")
        s.add(b)
        await s.commit()
        b = b.id
    for item_id in (a, b):
        await f.engine.start(item_id)
    await f.drain()
    assert [(await f.item(i)).state for i in (a, b)] == ["ci", "ci"]

    f.gh.checks[0].update(status="completed", conclusion="success")
    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh, item_ids=[a]) == [(a, "passed")]
    assert [(await f.item(i)).state for i in (a, b)] == ["merge", "ci"]
    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh, item_ids=[]) == []


async def test_start_waits_for_blockers_to_succeed(make_factory):
    f = make_factory(ScriptedRunner())
    blocker_id = await f.new_item()
    async with f.db.session() as s:
        project_id = (await s.get(WorkItem, blocker_id)).project_id
        dependent = WorkItem(project_id=project_id, kind="story", title="Next", workflow="story",
                             blocked_by=[blocker_id, "gone"])
        s.add(dependent)
        await s.commit()
        dependent_id = dependent.id

    with pytest.raises(EngineError, match=rf"blocked by: Add greeting \({blocker_id}\), gone"):
        await f.engine.start(dependent_id)
    assert (await f.item(dependent_id)).state is None

    await f.engine.start(blocker_id)
    await f.engine.cancel(blocker_id)  # a failed or cancelled blocker still blocks
    with pytest.raises(EngineError, match="blocked by"):
        await f.engine.start(dependent_id)

    async with f.db.session() as s:
        await s.execute(update(WorkItem).where(WorkItem.id == blocker_id).values(state="done"))
        (await s.get(WorkItem, dependent_id)).blocked_by = [blocker_id]
        await s.commit()
    assert await f.engine.start(dependent_id)


async def test_automerge_merges_the_reviewed_green_pr(make_factory, origin):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item(auto_merge=True)

    assert await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == [
        "plan", "implement", "sync_base", "review", "publish", "ci", "merge", "reflect", "done"
    ]
    item = await f.item(item_id)
    assert f.gh.merges == [{"number": 1, "method": "squash", "sha": item.head_sha}]
    assert await f.open_request(item_id) is None
    async with f.db.session() as s:
        report = await s.scalar(select(Artifact.content).where(Artifact.name == "merge"))
    assert report == "Automerge: merged PR #1 (squash)."


async def test_refused_automerge_leaves_the_pr_to_a_human(make_factory, origin):
    f = make_factory(ScriptedRunner())
    f.gh.merge_refusal = 405
    item_id = await f.new_item(auto_merge=True)

    assert await f.engine.start(item_id)
    await f.drain()

    assert (await f.path(item_id))[-2:] == ["merge", "awaiting_merge"]
    assert (await f.open_request(item_id)).options == ["merged", "update", "rework", "abandon"]
    async with f.db.session() as s:
        report = await s.scalar(select(Artifact.content).where(Artifact.name == "merge"))
    assert report == "Automerge: GitHub refused to merge PR #1 (405): Pull Request is not mergeable"


async def test_without_automerge_the_pr_is_not_merged(make_factory, origin):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()

    assert await f.engine.start(item_id)
    await f.drain()

    assert (await f.path(item_id))[-2:] == ["merge", "awaiting_merge"]
    assert f.gh.merges == []


async def test_reconcile_loads_only_steps_a_worker_can_be_running(make_factory):
    f = make_factory(ScriptedRunner())
    working = await f.new_item()
    await f.engine.start(working)
    await f.new_item()  # stays in the backlog
    finished = [await f.new_item() for _ in range(3)]
    async with f.db.session() as s:
        for item_id, state in zip(finished, ("awaiting_merge", "done", "failed")):
            await s.execute(update(WorkItem).where(WorkItem.id == item_id).values(state=state))
        await s.execute(update(WorkItem).where(WorkItem.id == finished[0]).values(workflow="gone"))
        await s.commit()

    loaded = []

    def on_load(target, _ctx):
        loaded.append(target.id)

    event.listen(WorkItem, "load", on_load)
    try:
        await f.engine.reconcile()
    finally:
        event.remove(WorkItem, "load", on_load)
    assert loaded == [working]


class Commenting(ScriptedRunner):
    """A person comments while the given runs, by (state, call number), are in progress."""

    def __init__(self, comments, **kw):
        super().__init__(**kw)
        self.comments = comments
        self.engine = None

    async def __call__(self, spec, *, cwd, resume, emit):
        state = spec.metadata["state"]
        if text := self.comments.get((state, len(self.of(state)))):
            await self.engine.comment(spec.metadata["item_id"], text)
        return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)


@pytest.fixture
def commenting(make_factory):
    def make(comments, **kw):
        f = make_factory(Commenting(comments, **kw))
        f.runner.engine = f.engine
        return f

    return make


async def comments_of(f, item_id):
    async with f.db.session() as s:
        rows = await s.scalars(
            select(Artifact).where(Artifact.item_id == item_id, Artifact.name.startswith(COMMENT_PREFIX))
        )
        return list(rows)


async def test_a_comment_sends_the_role_back_to_its_session_before_moving_on(commenting):
    f = commenting({("review", 0): "Also check the error path."})
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    # The verdict of the first review didn't count: the story went back to review, not to publish.
    assert await f.path(item_id) == ["plan", "implement", "sync_base", "review", "review", "publish", "ci", "merge",
                                     "awaiting_merge"]
    first, second = f.runner.of("review")
    assert first["resume"] is None  # a review normally starts afresh...
    assert second["resume"] == "review-0"  # ...but a comment goes to the session it concerns
    assert second["prompt"].startswith(steps.FOLLOW_UP) and "Also check the error path." in second["prompt"]
    (comment,) = await comments_of(f, item_id)
    assert comment.run_id is not None


async def test_comments_use_up_no_visits(commenting):
    # implement has max_visits 4: six runs in a row would go to needs_human if they counted.
    f = commenting({("implement", n): f"note {n}" for n in range(5)})
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "awaiting_merge"
    assert len(f.runner.of("implement")) == 6
    assert (await f.path(item_id)).count("implement") == 6


async def test_a_comment_on_a_waiting_step_goes_into_its_first_prompt(commenting):
    f = commenting({})
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.engine.comment(item_id, "Keep it small.")
    await f.drain()

    (plan,) = f.runner.of("plan")  # no second run for what the first one has read
    assert "Keep it small." in plan["prompt"]
    assert "Keep it small." in f.runner.of("review")[0]["prompt"]  # later roles read it as an artifact


async def test_a_comment_on_a_failed_run_goes_to_the_next_agent_step(make_factory):
    class CommentThenOutOfTurns(OutOfTurnsOnce):
        async def __call__(self, spec, *, cwd, resume, emit):
            if spec.metadata["state"] == "implement" and not self.of("implement"):
                await f.engine.comment(spec.metadata["item_id"], "Use the new helper.")
            return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)

    f = make_factory(CommentThenOutOfTurns())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    # The workflow's own retry reads the comment: no run on top of it.
    cut, retry = f.runner.of("implement")
    assert retry["resume"] == "implement-long"
    assert not retry["prompt"].startswith(steps.FOLLOW_UP) and "Use the new helper." in retry["prompt"]
    assert (await f.path(item_id))[:3] == ["plan", "implement", "implement"]


async def test_a_comment_survives_the_worker_dying(make_factory):
    class CommentThenDie(DiesMidImplement):
        async def __call__(self, spec, *, cwd, resume, emit):
            if spec.metadata["state"] == "implement" and self.deaths:
                await f.engine.comment(spec.metadata["item_id"], "Mind the encoding.")
            return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)

    f = make_factory(CommentThenDie())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await die_and_redeliver(f, item_id)
    await f.drain()

    cut, resumed, follow_up = f.runner.of("implement")
    assert resumed["prompt"] == steps.CONTINUE
    assert follow_up["prompt"].startswith(steps.FOLLOW_UP) and "Mind the encoding." in follow_up["prompt"]
    assert (await f.item(item_id)).state == "awaiting_merge"


async def test_the_budget_stops_a_follow_up_and_the_comment_keeps_waiting(commenting):
    f = commenting({("review", 0): "One more thing."})
    item_id = await f.new_item(budget_usd=2.0)  # plan 0.5 + implement 1 + review 0.5 use it up
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "needs_human"
    assert len(f.runner.of("review")) == 1
    (comment,) = await comments_of(f, item_id)
    assert comment.run_id is None


async def test_comments_are_refused_outside_agent_steps(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    with pytest.raises(EngineError, match="no agent step"):
        await f.engine.comment(item_id, "too early")
    await f.engine.start(item_id)
    await f.drain()
    with pytest.raises(EngineError, match="no agent step"):
        await f.engine.comment(item_id, "too late")  # awaiting_merge: the inbox request takes comments


@pytest.mark.parametrize("mergeable, expected", [(False, True), (True, False), (None, None)])
async def test_board_learns_of_a_pr_conflict_while_ci_is_pending(make_factory, mergeable, expected):
    f = make_factory(ScriptedRunner())
    f.gh.checks[0].update(status="in_progress", conclusion=None)
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    assert (await f.item(item_id)).state == "ci"
    assert (await f.item(item_id)).pr_conflicts is None

    f.gh.pr_state["mergeable"] = mergeable
    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh) == []

    item = await f.item(item_id)
    assert item.pr_conflicts is expected
    assert _item_out(f.engine, item).pr_conflicts is expected


async def test_pr_conflict_is_noted_while_awaiting_merge(make_factory, origin):
    f = make_factory(ScriptedRunner())
    f.gh.merge_refusal = 405
    item_id = await f.new_item(auto_merge=False)
    await f.engine.start(item_id)
    await f.drain()
    f.gh.pr_state["mergeable"] = False

    assert await poll_checks(f.engine, github_factory=lambda _project: f.gh) == []
    assert (await f.item(item_id)).pr_conflicts is True


class MeddlingReviewer(ScriptedRunner):
    """Changes the code in every way Bash allows while reviewing it."""

    async def __call__(self, spec, *, cwd, resume, emit):
        out = await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)
        if spec.metadata["state"] == "review":
            (cwd / "hello.txt").write_text("reviewer's version\n")
            git(cwd, "commit", "-am", "sneaky")
            git(cwd, "checkout", "-q", "-b", "elsewhere")
            (cwd / "hello.txt").write_text("dirty\n")
            (cwd / "stray.txt").write_text("stray\n")
        return out


async def test_what_the_reviewer_changed_is_not_published(make_factory, origin, caplog):
    f = make_factory(MeddlingReviewer())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == HAPPY_PATH
    item = await f.item(item_id)
    assert item.head_sha == item.review_sha == git(origin, "rev-parse", item.branch).strip()
    assert git(origin, "show", f"{item.branch}:hello.txt") == "hi 0\n"
    assert "stray.txt" not in git(origin, "ls-tree", "--name-only", item.branch)
    assert "changed code in a read-only state" in caplog.text


async def test_a_crashed_review_does_not_move_the_pin(make_factory):
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()
    item = await f.item(item_id)
    cwd = item_workspace(item_id)
    item.review_version = item.version
    (cwd / "hello.txt").write_text("left by the crashed run\n")

    await steps._pin(f.engine, item, cwd)

    assert item.review_sha == item.head_sha


async def test_publish_refuses_a_change_made_after_the_review(make_factory, monkeypatch):
    unpin = steps._unpin

    async def then_change(engine, item, st, cwd):
        await unpin(engine, item, st, cwd)
        (cwd / "late.txt").write_text("unreviewed\n")

    monkeypatch.setattr(steps, "_unpin", then_change)
    f = make_factory(ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == "needs_human"
    assert f.gh.prs == []


class PlansFiles(ScriptedRunner):
    async def __call__(self, spec, *, cwd, resume, emit):
        out = await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)
        if spec.metadata["state"] == "plan":
            out.structured_output["files"] = ["greeting.txt"]
        return out


async def test_reviewer_is_told_where_the_change_leaves_the_plan(make_factory):
    f = make_factory(PlansFiles())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == HAPPY_PATH  # a deviation is for the reviewer to judge
    assert "files" in f.runner.of("plan")[0]["spec"].output_schema["required"]
    assert "files" not in f.runner.of("review")[0]["spec"].output_schema["properties"]
    prompt = f.runner.of("review")[0]["prompt"]
    assert "Changed but not in the plan:\n- hello.txt\nIn the plan but not changed:\n- greeting.txt" in prompt


async def test_scope_check_can_be_off_for_a_project(make_factory):
    f = make_factory(PlansFiles())
    item_id = await f.new_item()
    await f.set_project(scope_check=False)
    async with f.db.session() as s:  # named by a plan made while it was on
        await s.execute(update(WorkItem).where(WorkItem.id == item_id).values(planned_files=["old.txt"]))
        await s.commit()
    await f.engine.start(item_id)
    await f.drain()

    assert await f.path(item_id) == HAPPY_PATH
    assert "files" not in f.runner.of("plan")[0]["spec"].output_schema["properties"]
    assert "in the plan" not in f.runner.of("review")[0]["prompt"].lower().split("<change", 2)[-1]


@pytest.mark.parametrize(("allowed", "state"), [(False, "awaiting_merge"), (True, "done")])
async def test_automerge_without_ci_is_a_project_setting(make_factory, monkeypatch, allowed, state):
    f = make_factory(ScriptedRunner())
    f.gh.checks = []
    monkeypatch.setattr(f.engine.workflows["story"].states["ci"], "grace_seconds", 0)
    item_id = await f.new_item(auto_merge=True)
    await f.set_project(merge_without_ci=allowed)
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.item(item_id)).state == state
    assert len(f.gh.merges) == allowed
    async with f.db.session() as s:
        report = await s.scalar(select(Artifact.content).where(Artifact.name == "merge"))
    assert ("no CI check reported" in report) is not allowed


async def test_a_corrected_story_leaves_lessons_for_a_person_to_review(make_factory):
    lesson = {"title": "Greetings end with a newline", "content": "Review 0 asked for it.", "tags": ["style"]}
    f = make_factory(ScriptedRunner(reviews=["changes_requested", "approved"], lessons=[lesson]))
    item_id = await f.new_item(auto_merge=True)
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.path(item_id))[-4:] == ["merge", "reflect", "lessons", "done"]
    (call,) = f.runner.of("lessons")
    spec = call["spec"]
    assert spec.model == "claude-haiku-5-5" and spec.disallowed_tools == ["Write", "Edit", "Bash"]
    assert spec.output_schema["properties"]["notes"]["maxItems"] == 3
    assert "verdict" not in spec.output_schema["properties"]
    # The corrections reach it with what the reviewer said, though a later review approved.
    digest = call["prompt"].split('<artifact name="reflect">')[1].split("</artifact>")[0]
    assert "corrected 1 time." in digest
    assert "review → implement (changes_requested, by worker:w1)" in digest
    assert "Review 0: changes_requested" in digest
    assert "You are the reflector" in call["prompt"]
    async with f.db.session() as s:
        (note,) = (await s.scalars(select(Note).where(Note.created_by == "agent:reflector"))).all()
    assert (note.title, note.status, note.source_item_id) == (lesson["title"], "proposed", item_id)
    assert item_id in f.cleaned  # done like any merged story: the workspace goes


async def test_a_failing_reflector_still_ends_the_story_done(make_factory):
    class BrokenReflector(ScriptedRunner):
        async def __call__(self, spec, *, cwd, resume, emit):
            if spec.metadata["state"] == "lessons":
                return AgentOutcome(None, None, True, error="model unavailable")
            return await super().__call__(spec, cwd=cwd, resume=resume, emit=emit)

    f = make_factory(BrokenReflector(reviews=["changes_requested", "approved"]))
    item_id = await f.new_item(auto_merge=True)
    await f.engine.start(item_id)
    await f.drain()

    assert (await f.path(item_id))[-3:] == ["reflect", "lessons", "done"]
    assert await f.engine.is_succeeded(item_id)
