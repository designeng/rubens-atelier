"""One work item: details, edits, workspace access and the lifecycle actions; answering requests."""

import asyncio
import logging
import re

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import gitops, terminal
from ..auth import SignedIn
from ..config import settings
from ..db import Artifact, Database, HumanRequest, ItemEvent, Project, Run, WorkItem
from ..diagram import diagram
from ..engine import Engine, EngineError
from ..execution import item_workspace
from ..github import GitHub
from ..scheduler import SchedulerError
from .deps import Db, Eng, Sched, _engine_error
from .helpers import _check_blockers, _column, _get_item_out, _item_with_progress
from .schemas import (
    Answer,
    ArtifactOut,
    CommentIn,
    EventOut,
    ItemDetail,
    ItemOut,
    ItemPatch,
    RequestOut,
    RunOut,
)

router = APIRouter()
log = logging.getLogger(__name__)


@router.get("/items/{item_id}")
async def get_item(item_id: str, db: Db, engine: Eng) -> ItemDetail:
    async with db.session() as s:
        item = await s.get(WorkItem, item_id)
        if item is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "item not found")
        runs = await s.scalars(select(Run).where(Run.item_id == item_id).order_by(Run.created_at))
        artifacts = list(
            await s.scalars(select(Artifact).where(Artifact.item_id == item_id).order_by(Artifact.created_at))
        )
        events = await s.scalars(select(ItemEvent).where(ItemEvent.item_id == item_id).order_by(ItemEvent.id))
        request = await s.scalar(
            select(HumanRequest).where(HumanRequest.item_id == item_id, HumanRequest.answer.is_(None))
        )
        errors = {a.run_id: a.content for a in artifacts if a.name == "error" and a.run_id}
        wf = engine.workflows.get(item.workflow)
        return ItemDetail(
            **(await _item_with_progress(engine, s, item)).model_dump(),
            body=item.body,
            runs=[RunOut.model_validate(r).model_copy(update={"error": errors.get(r.id)}) for r in runs],
            artifacts=[ArtifactOut.model_validate(a) for a in artifacts],
            events=[EventOut.model_validate(e) for e in events],
            open_request=RequestOut.model_validate(request) if request else None,
            diagram=diagram(wf) if wf and wf.is_process else None,
        )


@router.patch("/items/{item_id}")
async def update_item(item_id: str, body: ItemPatch, db: Db, engine: Eng) -> ItemOut:
    async with db.session() as s:
        item = await s.get(WorkItem, item_id)
        if item is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "item not found")
        old_priority = item.priority
        for field, value in body.model_dump(exclude_unset=True).items():
            if value is None and field in ("title", "body", "priority", "blocked_by", "auto_start"):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{field} cannot be null")
            if field == "blocked_by":
                value = await _check_blockers(s, item.id, item.project_id, value)
            setattr(item, field, value)
        await s.commit()
        if engine.scheduler and item.priority != old_priority:
            await engine.scheduler.reprioritize(item.id, item.version, old_priority, item.priority)
        if not (item.auto_start and item.state is None):
            return await _item_with_progress(engine, s, item)
    # Turning auto_start on, or dropping the last unfinished blocker, starts the item now.
    await engine.start_when_ready([item_id])
    return await _get_item_out(db, engine, item_id)


@router.get("/items/{item_id}/git")
async def item_git(item_id: str, db: Db, diff: bool = False) -> dict:
    """What is in the story's workspace right now, read-only: `git status`, the commits and the
    changes against the base branch (and with `diff=true` the full diff)."""
    async with db.session() as s:
        item = await s.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "item not found")
    cwd = item_workspace(item.id)
    if not item.branch or not (cwd / ".git").exists():
        raise HTTPException(status.HTTP_409_CONFLICT, "no workspace for this story (yet, or it is on another host)")
    return await gitops.snapshot(cwd, item.base_branch, diff)


class ExecIn(BaseModel):
    command: str = Field(min_length=1, max_length=terminal.COMMAND_LIMIT)


@router.post("/items/{item_id}/exec", status_code=status.HTTP_202_ACCEPTED)
async def exec_in_workspace(item_id: str, body: ExecIn, request: Request, db: Db, engine: Eng) -> dict:
    """Run a shell command in the story's workspace (on the worker); poll GET .../exec/{id}.
    Refused while an agent is working there, and unless the terminal is enabled and the API
    is token-protected."""
    if not settings.terminal_enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the terminal is disabled (HARNESS_TERMINAL_ENABLED)")
    if not settings.api_token:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the terminal needs HARNESS_API_TOKEN to be set")
    async with db.session() as s:
        item = await s.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "item not found")
    if not item.branch:
        raise HTTPException(status.HTTP_409_CONFLICT, "the story has no workspace yet")
    if _column(engine, item) == "working" and (st := engine.workflows[item.workflow].states[item.state]).agent:
        raise HTTPException(status.HTTP_409_CONFLICT, f"the {st.agent} agent is working in this workspace")
    redis = engine.store.r
    exec_id = await terminal.create(redis, item_id, body.command)
    if exec_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "another command is still running in this workspace")
    await request.app.state.exec_enqueue(exec_id)
    return {"id": exec_id}


@router.get("/items/{item_id}/exec/{exec_id}")
async def exec_result(item_id: str, exec_id: str, engine: Eng) -> dict:
    row = await terminal.get(engine.store.r, exec_id)
    if row is None or row["item_id"] != item_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "command not found (results are kept for an hour)")
    return {"id": exec_id, **{k: row.get(k) for k in ("command", "status", "exit_code", "output")}}


@router.post("/items/{item_id}/start", status_code=status.HTTP_202_ACCEPTED)
async def start_item(item_id: str, db: Db, engine: Eng, who: SignedIn, confirm_external: bool = False) -> ItemOut:
    """`confirm_external` acknowledges that a story imported from an outside author's issue is untrusted."""
    try:
        await engine.start(item_id, actor=who or "user", confirm_external=confirm_external)
    except EngineError as e:
        raise _engine_error(e) from None
    return await _get_item_out(db, engine, item_id)


@router.post("/items/{item_id}/comments", status_code=status.HTTP_202_ACCEPTED)
async def comment_item(item_id: str, body: CommentIn, db: Db, engine: Eng) -> ItemOut:
    """Comment on the story's agent step: the run in progress finishes, then the same role
    resumes its session to read the comment before the story moves on. Costs an extra run."""
    try:
        await engine.comment(item_id, body.body)
    except EngineError as e:
        raise _engine_error(e) from None
    return await _get_item_out(db, engine, item_id)


@router.post("/items/{item_id}/run-now", status_code=status.HTTP_202_ACCEPTED)
async def run_item_now(item_id: str, db: Db, engine: Eng, scheduler: Sched) -> ItemOut:
    """Start the story's agent step that waits for a slot now, even while the scheduler is
    paused or full: lets the operator resume stopped stories one by one."""
    async with db.session() as s:
        item = await s.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"item {item_id} not found")
    try:
        await scheduler.run_now(item.id, item.version)
    except SchedulerError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    return await _get_item_out(db, engine, item_id)


@router.post("/items/{item_id}/open-pr", status_code=status.HTTP_202_ACCEPTED)
async def open_pr(item_id: str, db: Db, engine: Eng, who: SignedIn) -> ItemOut:
    """Push the branch and open the PR now (or update the open one), whatever the story is doing.
    A running agent is cancelled; the review and CI steps are skipped."""
    try:
        await engine.run_action(item_id, "open_pr", who or "user")
    except EngineError as e:
        raise _engine_error(e) from None
    return await _get_item_out(db, engine, item_id)


@router.post("/items/{item_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
async def cancel_item(item_id: str, db: Db, engine: Eng, who: SignedIn) -> ItemOut:
    try:
        await engine.cancel(item_id, who or "user")
    except EngineError as e:
        raise _engine_error(e) from None
    return await _get_item_out(db, engine, item_id)


@router.post("/items/{item_id}/reopen", status_code=status.HTTP_202_ACCEPTED)
async def reopen_item(item_id: str, db: Db, engine: Eng, who: SignedIn) -> ItemOut:
    """Return a failed or cancelled story to the backlog, to edit it and start it again."""
    try:
        await engine.reopen(item_id, who or "user")
    except EngineError as e:
        raise _engine_error(e) from None
    return await _get_item_out(db, engine, item_id)


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_item(item_id: str, engine: Eng) -> Response:
    """Delete a backlog, failed or cancelled story with its history. The confirmation is the client's."""
    try:
        await engine.delete(item_id)
    except EngineError as e:
        raise _engine_error(e) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/requests/{request_id}/answer")
async def answer_request(request_id: str, body: Answer, db: Db, engine: Eng, who: SignedIn) -> dict:
    """`merged` is taken only when GitHub says the PR is merged: 409 when it isn't, 502 when GitHub
    can't be asked."""
    if body.option == "merged":
        await _check_merged(db, engine, request_id)
    try:
        moved = await engine.answer(request_id, body.option, body.comment, who or "user")
    except EngineError as e:
        raise _engine_error(e) from None
    return {"advanced": moved}


async def _check_merged(db: Database, engine: Engine, request_id: str) -> None:
    """A done story can't be reopened and starts the ones that wait for it, so a person's word that
    the PR is merged is not enough. Requests of other states pass: there is no PR to ask about."""
    async with db.session() as s:
        req = await s.get(HumanRequest, request_id)
        if req is None or req.answer is not None:
            return  # the engine says what is wrong
        item = await s.get_one(WorkItem, req.item_id)
        project = await s.get_one(Project, item.project_id)
    wf = engine.workflows.get(item.workflow)
    st = wf.states.get(req.state) if wf else None
    if st is None or st.watch != "merge":
        return

    def refuse(why: str, code: int = status.HTTP_409_CONFLICT) -> HTTPException:
        return HTTPException(code, why)

    number = re.search(r"/pull/(\d+)", item.pr_url or "")
    if not number:
        raise refuse("There is no pull request to check, so it can't be marked as merged.")
    try:
        gh = GitHub.for_project(project)
    except RuntimeError as e:
        raise refuse(f"GitHub can't be asked: {e}.") from None
    try:
        async with asyncio.timeout(10):
            pr = await gh.get_pr(project.repo, int(number[1]))
    except (httpx.HTTPError, TimeoutError) as e:
        log.warning("item %s: could not check PR #%s: %s", item.id, number[1], e)
        raise refuse(
            f"Couldn't check PR #{number[1]} on GitHub. Nothing changed: try again.", status.HTTP_502_BAD_GATEWAY
        ) from None
    finally:
        await gh.aclose()
    if pr.get("merged_at") or pr.get("merged"):
        return
    if pr.get("state") == "closed":
        raise refuse(f"PR #{number[1]} was closed without merging. Send the story back or abandon it.")
    raise refuse(f"PR #{number[1]} isn't merged yet. Merge it on GitHub first.")
