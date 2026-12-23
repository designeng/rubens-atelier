"""Check states: external conditions the workflow waits for without holding a worker.

`poll_checks` evaluates items sitting in a check state, and in a human state that `watch`es
a check (the person may answer first; whoever does wins). GitHub webhooks (app.webhooks)
trigger it for just the items an event concerns; celery beat runs it over all of them as a
fallback for lost deliveries and for time-based verdicts (no_checks, timeout). A check
returns a verdict once it knows the outcome, or None to be asked again next poll;
details (e.g. which CI jobs failed and their log tails) become an artifact that the
next agent sees.

The ci check sorts out failures the code is not to blame for before an agent is started: jobs
that fail on the base branch too, and jobs that pass when run again.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass

import httpx
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .db import Artifact, Project, WorkItem, aware, utcnow
from .engine import Engine
from .github import GitHub
from .workflow import ERROR, State

log = logging.getLogger(__name__)

# Conclusions that fail the gate. neutral/skipped/success pass.
FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
MAX_LOGS = 3
LOG_TAIL = 5_000
ACTION_REQUIRED = "action_required"
# Artifact recording the rerun of a commit's failed jobs (see `Rerun`). Bookkeeping, kept out of
# agents' prompts (reflection.HIDDEN).
CI_RERUN = "ci_rerun"


@dataclass
class CheckContext:
    engine: Engine
    gh: GitHub
    project: Project
    item: WorkItem
    state: State
    waited: float  # seconds since the item entered the state
    # Set by a check that looked at the PR: does GitHub report conflicts with the base (None = not known yet)?
    pr_conflicts: bool | None = None
    pr_seen: bool = False


@dataclass
class Result:
    name: str
    done: bool
    conclusion: str | None
    url: str | None = None
    summary: str | None = None
    job_id: int | None = None  # GitHub Actions job, whose log we can fetch and which we can rerun

    @property
    def failed(self) -> bool:
        return self.done and self.conclusion in FAILED_CONCLUSIONS


class Rerun(BaseModel):
    """What the `ci_rerun` artifact holds."""

    head_sha: str
    jobs: dict[int, str] = {}  # rerun: name by the id of the failed attempt
    busy: list[int] = []  # not rerun yet, GitHub was still finishing their workflow run: try again


Check = Callable[[CheckContext], Awaitable[tuple[str | None, str]]]


async def ci(ctx: CheckContext) -> tuple[str | None, str]:
    """GitHub checks and commit statuses on the PR's head commit, judged once all have finished.
    If everything that failed fails on the base branch too, the verdict is `preexisting`. Otherwise
    failed GitHub Actions jobs are rerun, once per commit, before the verdict is `failed`."""
    repo, sha = ctx.project.repo, ctx.item.head_sha
    if not sha:
        return ERROR, "no pushed commit is recorded for this item"
    results = await _results(ctx.gh, repo, sha)
    # Read after the results: a rerun recorded in between then explains the old failures among them.
    async with ctx.engine.db.session() as s:
        mark = await _find_rerun(s, ctx.item.id, sha)
    rerun = Rerun.model_validate_json(mark.content) if mark else Rerun(head_sha=sha)
    # Passing outcomes get an artifact too, superseding an earlier failure report.
    if not results and not rerun.jobs:
        if ctx.waited >= ctx.state.grace_seconds:
            return "no_checks", f"No CI checks reported on {sha[:12]}."
        await _look_at_pr(ctx)
        return None, ""
    # GitHub may go on reporting a job we have rerun as failed, or not list its new attempt yet.
    superseded = any(r.failed and r.job_id in rerun.jobs for r in results)
    unlisted = set(rerun.jobs.values()) - {r.name for r in results}
    if superseded or unlisted or not all(r.done for r in results):
        await _look_at_pr(ctx)
        return None, ""

    failed = [r for r in results if r.failed]
    if not failed:
        return "passed", f"CI passed on {sha[:12]}: " + ", ".join(r.name for r in results)
    if waiting := [r for r in failed if r.conclusion == ACTION_REQUIRED]:
        names = ", ".join(r.name for r in waiting)
        intro = f"CI on {sha[:12]} needs a person to act on GitHub: {names}."
        return ERROR, await _describe(ctx.gh, repo, intro, failed)

    base = ctx.item.base_branch
    on_base = {r.name: r for r in await _results(ctx.gh, repo, base) if r.failed} if base else {}
    if all(r.name in on_base for r in failed):
        intro = f"CI failed on {sha[:12]}, but every failed check also fails on the head of {base}."
        return "preexisting", await _describe(ctx.gh, repo, intro, failed, on_base)
    known = any(r.name in on_base for r in failed)
    if not known and all(r.job_id for r in failed) and await _rerun(ctx, sha, failed):
        await _look_at_pr(ctx)
        return None, ""
    intro = f"CI failed on {sha[:12]}. Find the root cause, fix it and commit; do not disable checks."
    return "failed", await _describe(ctx.gh, repo, intro, failed, on_base)


async def _results(gh: GitHub, repo: str, ref: str) -> list[Result]:
    results = [
        Result(
            name=r["name"],
            done=r["status"] == "completed",
            conclusion=r.get("conclusion"),
            url=r.get("details_url") or r.get("html_url"),
            summary=(r.get("output") or {}).get("summary"),
            job_id=r["id"] if (r.get("app") or {}).get("slug") == "github-actions" else None,
        )
        for r in await gh.check_runs(repo, ref)
    ]
    for st in (await gh.commit_status(repo, ref)).get("statuses", []):
        state = st["state"]  # pending | success | failure | error
        results.append(
            Result(st["context"], state != "pending", "success" if state == "success" else "failure",
                   st.get("target_url"), st.get("description"))
        )
    return results


async def _find_rerun(s: AsyncSession, item_id: str, sha: str) -> Artifact | None:
    marks = await s.scalars(select(Artifact).where(Artifact.item_id == item_id, Artifact.name == CI_RERUN))
    return next((a for a in marks if Rerun.model_validate_json(a.content).head_sha == sha), None)


async def _rerun(ctx: CheckContext, sha: str, failed: list[Result]) -> bool:
    """Rerun the failed GitHub Actions jobs. True: wait for the new results. False: they have had
    their rerun, or GitHub refuses it.
    The mark is written before the calls and under the item's lock, so of two polls at once
    (webhook and beat) one reruns the jobs and the other waits."""
    names = {r.job_id: r.name for r in failed if r.job_id}
    async with ctx.engine.db.session() as s:
        item = await s.get(WorkItem, ctx.item.id, with_for_update=True)
        if item is None or item.version != ctx.item.version:
            return True  # moved on: `advance` would ignore a verdict anyway
        mark = await _find_rerun(s, item.id, sha)
        if mark is None:
            rerun = Rerun(head_sha=sha)
            mark = Artifact(item_id=item.id, name=CI_RERUN)
            s.add(mark)
        else:
            rerun = Rerun.model_validate_json(mark.content)
            if names.keys() <= rerun.jobs.keys():
                return True  # another poll is at it
            if not names.keys() <= set(rerun.busy):
                return False
        rerun.jobs |= names
        rerun.busy = []
        mark.content = rerun.model_dump_json()
        await s.commit()
        mark_id = mark.id

    # A workflow run takes one rerun at a time, so its failed jobs have to go together.
    groups: dict[str, list[int]] = {}
    for r in failed:
        if r.job_id:
            run = re.search(r"/actions/runs/(\d+)", r.url or "")
            groups.setdefault(run[1] if run else f"job {r.job_id}", []).append(r.job_id)
    refused = False
    for run_id, job_ids in groups.items():
        try:
            if len(job_ids) > 1:
                await ctx.gh.rerun_failed_jobs(ctx.project.repo, int(run_id))
            else:
                await ctx.gh.rerun_job(ctx.project.repo, job_ids[0])
        except Exception as e:
            # Not rerun: their old results count again.
            for job_id in job_ids:
                del rerun.jobs[job_id]
            if _already_running(e):
                rerun.busy += job_ids
            else:
                log.warning("could not rerun CI jobs %s of item %s", job_ids, ctx.item.id, exc_info=True)
                refused = True
    if refused or rerun.busy:
        async with ctx.engine.db.session() as s:
            content = rerun.model_dump_json()
            await s.execute(update(Artifact).where(Artifact.id == mark_id).values(content=content))
            await s.commit()
    return not refused


def _already_running(e: Exception) -> bool:
    """GitHub answers 403 both to this and to a missing permission; only the message differs."""
    return isinstance(e, httpx.HTTPStatusError) and "already running" in e.response.text.lower()


async def _look_at_pr(ctx: CheckContext) -> None:
    """While the item waits, note whether its PR conflicts with the base, for the board. Best effort:
    CI's own verdict never depends on it."""
    match = re.search(r"/pull/(\d+)", ctx.item.pr_url or "")
    if not match:
        return
    try:
        pr = await ctx.gh.get_pr(ctx.project.repo, int(match[1]))
    except Exception:
        log.warning("could not read PR %s of item %s", match[1], ctx.item.id, exc_info=True)
        return
    ctx.pr_seen, ctx.pr_conflicts = True, _conflicts(pr)


def _conflicts(pr: dict) -> bool | None:
    """`mergeable` is None while GitHub is still computing it."""
    return None if pr.get("mergeable") is None else pr["mergeable"] is False


async def _describe(
    gh: GitHub, repo: str, intro: str, failed: list[Result], on_base: dict[str, Result] | None = None
) -> str:
    """`on_base`: the failed checks of the base branch by name; those in `failed` are marked."""
    parts = [intro]
    for i, r in enumerate(failed):
        part = f"### {r.name}: {r.conclusion}\n{r.url or ''}"
        if same := (on_base or {}).get(r.name):
            part += f"\nAlso fails on the base branch: {same.url or same.conclusion}"
        parts.append(f"{part}\n{r.summary or ''}".rstrip())
        if r.job_id and i < MAX_LOGS:
            try:
                log_text = await gh.job_log(repo, r.job_id)
                parts.append(f"```\n{log_text[-LOG_TAIL:]}\n```")
            except Exception as e:
                parts.append(f"(log unavailable: {e})")
    return "\n\n".join(parts)


async def merge(ctx: CheckContext) -> tuple[str | None, str]:
    """Has the item's PR been merged (`merged`) or closed without merging (`abandon`)? With
    project automerge on, a PR that conflicts with its base goes back to work by itself (`update`);
    `mergeable` is None while GitHub is still computing it, which the next poll asks again."""
    match = re.search(r"/pull/(\d+)", ctx.item.pr_url or "")
    if not match:
        return None, ""
    pr = await ctx.gh.get_pr(ctx.project.repo, int(match[1]))
    if pr.get("merged_at") or pr.get("merged"):
        return "merged", f"PR #{pr['number']} was merged on GitHub."
    if pr.get("state") == "closed":
        return "abandon", f"PR #{pr['number']} was closed on GitHub without merging."
    ctx.pr_seen, ctx.pr_conflicts = True, _conflicts(pr)
    if ctx.project.auto_merge and pr.get("mergeable") is False:
        return "update", f"PR #{pr['number']} conflicts with {ctx.item.base_branch}."
    return None, ""


CHECKS: dict[str, Check] = {"ci": ci, "merge": merge}


async def celery_enqueue(item_ids: list[str]) -> None:
    """Evaluate just these items on a worker (see app.webhooks)."""
    from .celery_app import poll_checks as task

    await asyncio.to_thread(task.apply_async, args=[item_ids])


def watched_states(engine: Engine) -> set[str]:
    """Names of the states whose items `poll_checks` evaluates."""
    return {n for wf in engine.workflows.values() for n, st in wf.states.items() if st.check or st.watch}


async def _save_pr_conflicts(engine: Engine, item_id: str, value: bool | None) -> None:
    async with engine.db.session() as s:
        await s.execute(update(WorkItem).where(WorkItem.id == item_id).values(pr_conflicts=value))
        await s.commit()


async def poll_checks(
    engine: Engine,
    github_factory: Callable[[Project], GitHub] = GitHub.for_project,
    item_ids: Collection[str] | None = None,
) -> list[tuple[str, str]]:
    """Evaluate every item in a check state (only `item_ids`, if given); returns
    (item_id, verdict) for those that moved."""
    check_states = watched_states(engine)
    if not check_states or item_ids is not None and not item_ids:
        return []
    query = select(WorkItem).where(WorkItem.state.in_(check_states))
    if item_ids is not None:
        query = query.where(WorkItem.id.in_(item_ids))
    async with engine.db.session() as s:
        items = (await s.scalars(query)).all()
        project_ids = {i.project_id for i in items}
        projects = {p.id: p for p in await s.scalars(select(Project).where(Project.id.in_(project_ids)))}
    if not items:
        return []

    moved = []
    clients: dict[int | None, GitHub] = {}
    try:
        for item in items:
            wf = engine.workflows.get(item.workflow)
            st = wf.states.get(item.state) if wf else None
            name = st.check or st.watch if st else None
            if name is None:
                continue
            waited = (utcnow() - aware(item.updated_at)).total_seconds()
            check = CHECKS.get(name)
            if check is None:
                verdict, details = ERROR, f"unknown check {name!r}"
            else:
                try:
                    project = projects[item.project_id]
                    if project.installation_id not in clients:
                        clients[project.installation_id] = github_factory(project)
                    context = CheckContext(
                        engine, clients[project.installation_id], project, item, st, waited
                    )
                    verdict, details = await check(context)
                    if context.pr_seen and context.pr_conflicts != item.pr_conflicts:
                        await _save_pr_conflicts(engine, item.id, context.pr_conflicts)
                except Exception:
                    # Transient (GitHub hiccup) until proven otherwise: try again next poll.
                    log.exception("check %s for item %s failed", name, item.id)
                    verdict, details = None, ""
            if verdict is None and st.check and waited >= st.timeout_seconds:
                verdict, details = "timeout", f"{name} gave no result within {st.timeout_seconds}s"
            if verdict is None:
                continue
            if details:
                async with engine.db.session() as s:
                    s.add(Artifact(item_id=item.id, name=name, content=details))
                    await s.commit()
            if await engine.advance(item.id, item.version, verdict, actor=f"check:{name}"):
                moved.append((item.id, verdict))
                if verdict != "merged":  # the work goes on, so what we knew of the PR is stale
                    await _save_pr_conflicts(engine, item.id, None)
    finally:
        for gh in clients.values():
            await gh.aclose()
    return moved
