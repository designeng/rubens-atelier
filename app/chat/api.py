"""Chats in the HTTP API: invite a colleague, read a conversation, close it."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from .. import approvals
from ..board_api.deps import Db, Eng, _project
from ..board_api.schemas import Orm
from ..db import ChatMessage, Contact, Conversation, Employee, EmployeeAction
from . import BOT_KEY
from .service import create_invite

router = APIRouter()


class InviteOut(BaseModel):
    command: str = Field(description="What to send to the bot")
    url: str | None = Field(description="Link that does the same; null until the bot (python -m app.chat) has run")
    expires_at: datetime


class ConversationOut(BaseModel):
    id: str
    employee: str
    contact: str
    channel: str
    active: bool
    created_at: datetime
    last_message_at: datetime | None


class MessageOut(Orm):
    id: int
    direction: str  # in: from the person, out: from the employee
    text: str
    task_id: str | None
    action_id: str | None  # out: written by the harness about this action
    cost_usd: float | None
    error: str | None  # why an answer was not delivered
    created_at: datetime
    handled_at: datetime | None  # in: answered, out: delivered


@router.post("/employees/{employee_id}/invites", status_code=status.HTTP_201_CREATED)
async def invite(employee_id: str, db: Db, engine: Eng) -> InviteOut:
    """A one-time invite to talk to the employee, valid for a day. Whoever uses it first gets in, so
    send it to the colleague personally."""
    async with db.session() as s:
        employee = await s.get(Employee, employee_id)
    if employee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "employee not found")
    if not employee.active:
        raise HTTPException(status.HTTP_409_CONFLICT, "the employee is inactive")
    if "telegram" not in employee.chat_channels:
        raise HTTPException(status.HTTP_409_CONFLICT, "Telegram chat is turned off in the employee's settings")
    redis = engine.store.r
    code, expires_at = await create_invite(redis, employee_id)
    prefix = await redis.get(BOT_KEY)
    return InviteOut(command=f"/start {code}", url=f"{prefix}{code}" if prefix else None, expires_at=expires_at)


@router.get("/projects/{slug}/conversations")
async def list_conversations(slug: str, db: Db) -> list[ConversationOut]:
    project = await _project(db, slug)
    last = (
        select(func.max(ChatMessage.created_at))
        .where(ChatMessage.conversation_id == Conversation.id)
        .scalar_subquery()
    )
    async with db.session() as s:
        rows = await s.execute(
            select(Conversation, Contact.name, Employee.slug, last)
            .join(Contact, Contact.id == Conversation.contact_id)
            .join(Employee, Employee.id == Conversation.employee_id)
            .where(Contact.project_id == project.id)
            .order_by(Conversation.created_at)
        )
        return [
            ConversationOut(
                id=c.id, employee=employee, contact=contact, channel=c.channel, active=c.active,
                created_at=c.created_at, last_message_at=at,
            )
            for c, contact, employee, at in rows
        ]


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: str,
    db: Db,
    before: Annotated[int | None, Query(description="Only messages older than this id")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[MessageOut]:
    """The newest messages, oldest first."""
    async with db.session() as s:
        await _get(s, conversation_id)
        query = select(ChatMessage).where(ChatMessage.conversation_id == conversation_id)
        if before is not None:
            query = query.where(ChatMessage.id < before)
        rows = list(await s.scalars(query.order_by(ChatMessage.id.desc()).limit(limit)))
    return [MessageOut.model_validate(m) for m in reversed(rows)]


@router.post("/conversations/{conversation_id}/close", status_code=status.HTTP_204_NO_CONTENT)
async def close_conversation(conversation_id: str, db: Db) -> None:
    """Take the person's access away: the bot ignores them until they get a new invite. Actions from
    this chat that have not begun are withdrawn."""
    async with db.session() as s:
        await _get(s, conversation_id)
        # The update locks the row: an action being approved right now is either begun before or withdrawn.
        await s.execute(update(Conversation).where(Conversation.id == conversation_id).values(active=False))
        await approvals.withdraw(
            s, EmployeeAction.conversation_id == conversation_id, reason="the chat was closed",
            statuses=(approvals.PENDING, approvals.APPROVED),
        )
        await s.commit()


async def _get(s, conversation_id: str) -> Conversation:
    conversation = await s.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found")
    return conversation
