"""Employees' actions in the HTTP API: the journal, and a person's decisions (see approvals.py)."""

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select

from . import approvals, toolbox
from .auth import SignedIn
from .board_api.deps import Db, _project
from .connectors import Scope, Tool, ToolError
from .db import EffectReceipt, Employee, EmployeeAction, Project

log = logging.getLogger(__name__)
router = APIRouter()

Status = Literal[
    "pending", "approved", "executing", "done", "failed", "unknown", "rejected", "expired", "withdrawn"
]
# Everybody shares one API token, so who decides is taken at their word and marked as such in the journal.
By = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
BY = Field(default="", description="Who decides, for the journal; not verified")
Comment = Annotated[str, StringConstraints(max_length=2000)]


class ReceiptOut(BaseModel):
    """Proof that the action took effect outside the harness."""

    source: approvals.Source = Field(
        description="How it is known: the outside system's answer, a later look at it, or a person's word"
    )
    by: str | None = Field(description="The person")
    ref: str | None = Field(description="What was created or changed, as the outside system names it")
    version: str | None = Field(description="Its version after the change")
    exact: bool = Field(description="False: it fits the action, but somebody else may have done the same")
    text: str
    digest: str
    observed_at: datetime


class SourceOut(BaseModel):
    """Something that had been read, in the same task or chat, before the action was proposed."""

    employee: str = Field(description="Who read it: in a process, perhaps a colleague in an earlier step")
    tool: str
    title: str = Field(description="One line, hidden characters spelled out. An outsider may have worded it")
    outside: bool = Field(description="It may repeat the words of people outside the team")
    ref: str
    owner: str = Field(description="Whose data it is, if that is known and it is one party's")


class ActionOut(BaseModel):
    id: str
    employee: str
    item_id: str | None
    conversation_id: str | None
    connector: str
    tool: str
    args: dict[str, Any]
    shown: list[tuple[str, str]] = Field(description="`args` as text for a person, hidden characters spelled out")
    digest: str
    status: Status
    created_at: datetime
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    comment: str | None
    started_at: datetime | None
    finished_at: datetime | None
    result: str | None
    resolved_by: str | None
    resolved_at: datetime | None
    receipts: list[ReceiptOut]
    sources: list[SourceOut] | None = Field(
        description="What the employee could have based it on; not proof that it did. null: not known"
    )
    has_original: bool = Field(description="There is something it answers to read: GET /actions/{id}/original")


class OriginalOut(BaseModel):
    """What the action answers, e.g. the letter of a reply. Somebody else's words."""

    fields: list[tuple[str, str]] = Field(description="Names and values, hidden characters spelled out")
    text: str


class ApproveIn(BaseModel):
    digest: str = Field(pattern=r"^[0-9a-f]{16,64}$", description="`digest` of the action you looked at")
    by: By = BY


class RejectIn(BaseModel):
    comment: Comment = Field(default="", description="Why; the employee reads it")
    by: By = BY


class ResolveIn(BaseModel):
    outcome: Literal["done", "failed"]
    comment: Comment = ""
    by: By = BY


async def celery_enqueue(action_id: str) -> None:
    from .celery_app import run_employee_action

    await asyncio.to_thread(run_employee_action.apply_async, args=[action_id])


@router.get("/projects/{slug}/actions")
async def list_actions(
    slug: str,
    db: Db,
    status: Annotated[Status | None, Query()] = None,
    item_id: str | None = None,
    before: Annotated[datetime | None, Query(description="Only those proposed before this time")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ActionOut]:
    """The journal, newest first. `status=pending` is what waits for a decision, `unknown` what
    somebody has to check."""
    project = await _project(db, slug)
    query = select(EmployeeAction, Employee.slug).join(Employee, Employee.id == EmployeeAction.employee_id)
    query = query.where(EmployeeAction.project_id == project.id)
    if status:
        query = query.where(EmployeeAction.status == status)
    if item_id:
        query = query.where(EmployeeAction.item_id == item_id)
    if before:
        query = query.where(EmployeeAction.created_at < before)
    async with db.session() as s:
        rows = (await s.execute(query.order_by(EmployeeAction.created_at.desc()).limit(limit))).all()
        receipts = await approvals.receipts(s, [action.id for action, _ in rows])
        return [_out(action, employee, receipts.get(action.id, [])) for action, employee in rows]


@router.get("/actions/{action_id}")
async def get_action(action_id: str, db: Db) -> ActionOut:
    async with db.session() as s:
        action = await s.get(EmployeeAction, action_id)
        if action is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "action not found")
        receipts = await approvals.receipts(s, [action_id])
        return _out(action, (await s.get_one(Employee, action.employee_id)).slug, receipts.get(action_id, []))


@router.get("/actions/{action_id}/original")
async def action_original(action_id: str, db: Db) -> OriginalOut:
    """Read what the action answers, as it is now, under the employee's rules. Nothing is stored."""
    async with db.session() as s:
        action = await s.get(EmployeeAction, action_id)
        if action is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "action not found")
        employee = await s.get_one(Employee, action.employee_id)
        project = await s.get_one(Project, action.project_id)
    tool = _tool(action)
    if tool is None or tool.original is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this action answers nothing that can be shown")
    scope = Scope(project.slug, employee.slug, settings=(employee.settings or {}).get(action.connector, {}))
    try:
        async with asyncio.timeout(30):
            found = await tool.original(scope, action.args)
    except ToolError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from None
    except Exception as e:  # of anything else only the type: it may carry credentials
        log.warning("action %s: could not read what it answers: %s", action_id, type(e).__name__)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"{action.connector} didn't answer: try again.") from None
    return OriginalOut(
        fields=[(name, approvals.visible(value)) for name, value in found.fields],
        text=approvals.visible(found.text),
    )


def _tool(action: EmployeeAction) -> Tool | None:
    return toolbox.writing_tools([action.connector]).get(approvals.name_of(action))


@router.post("/actions/{action_id}/approve", status_code=status.HTTP_202_ACCEPTED)
async def approve_action(action_id: str, body: ApproveIn, request: Request, db: Db, who: SignedIn) -> ActionOut:
    """Have the action carried out, exactly as shown. `digest` proves which arguments you saw."""
    await _decide(approvals.approve(db, action_id, body.digest, who or _by(body.by)))
    try:
        await request.app.state.actions_enqueue(action_id)
    except Exception:
        log.exception("action %s: could not be enqueued, beat will pick it up", action_id)
    return await get_action(action_id, db)


@router.post("/actions/{action_id}/reject")
async def reject_action(action_id: str, body: RejectIn, db: Db, who: SignedIn) -> ActionOut:
    await _decide(approvals.reject(db, action_id, who or _by(body.by), body.comment))
    return await get_action(action_id, db)


@router.post("/actions/{action_id}/resolve")
async def resolve_action(action_id: str, body: ResolveIn, db: Db, who: SignedIn) -> ActionOut:
    """Record what became of an `unknown` action, once you have checked. Runs nothing."""
    await _decide(approvals.resolve(db, action_id, body.outcome, who or _by(body.by), body.comment))
    return await get_action(action_id, db)


async def _decide(decision: Any) -> None:
    try:
        await decision
    except approvals.DecisionError as e:
        code = status.HTTP_404_NOT_FOUND if e.key == "not_found" else status.HTTP_409_CONFLICT
        raise HTTPException(code, str(e)) from None


def _by(name: str) -> str:
    return f"api: {name}" if name else "api"


def _out(action: EmployeeAction, employee: str, receipts: list[EffectReceipt]) -> ActionOut:
    built = ("employee", "shown", "receipts", "sources", "has_original")
    fields = {f: getattr(action, f) for f in ActionOut.model_fields if f not in built}
    proofs = [ReceiptOut.model_validate(r, from_attributes=True) for r in receipts]
    tool = _tool(action)
    return ActionOut(
        employee=employee,
        shown=approvals.shown(action.args),
        receipts=proofs,
        sources=None if action.sources is None else [
            SourceOut(**{k: approvals.visible(v) if isinstance(v, str) else v for k, v in source.items()})
            for source in action.sources
        ],
        has_original=bool(tool and tool.original),
        **fields,
    )
