"""Durable factory state in SQL (Postgres in production, SQLite in tests).

Redis keeps what is short-lived (queue, agent event streams, leases); this keeps
what the factory is about: projects, the work graph, and the history of every step.

  projects          tenants: one repo each, with its own verify command; without a repo only employees work there
  employees         virtual employees of a project: role, instructions, connectors, model
  work_items        epics / stories / tasks; `state` + `version` drive the workflow engine
  runs              one agent step of an item: which state, which harness task, which verdict
  artifacts         what steps hand to each other (implementation summary, review, human notes)
  human_requests    the inbox: decisions the workflow is waiting for
  item_events       every state change, for the board and for loop guards
  webhook_deliveries  events for the outgoing webhook and channels, and their delivery
  task_transcripts  a finished run's harness task and event stream, kept after Redis expires them
  contacts          people who talk to employees in a messenger
  conversations     a contact's chat with one employee, and its messages in chat_messages
  employee_actions  what employees proposed to change outside the harness: who approved it, what came of it
  effect_receipts   proof that such an action took effect outside; rows are only added
  schedules         when an employee gets a task or a message without anybody asking (see schedules.py)
  notes             project memory: lessons agents propose and people approve, put into later prompts

The schema is versioned with Alembic: change a model here, then `make revision m="..."`.
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, false, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


def aware(dt: datetime) -> datetime:
    # SQLite hands timestamps back naive; Postgres keeps the tz.
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    type_annotation_map = {
        dict[str, Any]: JSON,
        list[str]: JSON,
        list[dict[str, Any]]: JSON,
        datetime: DateTime(timezone=True),
    }


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    repo: Mapped[str | None] = mapped_column(String(200))  # GitHub owner/name; None = only employees work here
    base_branch: Mapped[str | None] = mapped_column(String(200))  # default: the repo's default branch
    verify_command: Mapped[str | None] = mapped_column(Text)
    # GitHub App installation that grants access to `repo`; None = the server-wide token.
    installation_id: Mapped[int | None] = mapped_column(BigInteger)
    # Merge a story's PR once it is reviewed and CI passed, instead of waiting for a human.
    auto_merge: Mapped[bool] = mapped_column(default=False)
    # Let automerge also merge a PR on which no CI check reported.
    merge_without_ci: Mapped[bool] = mapped_column(default=False)
    # Compare the files a plan names with the files the change touches (see scope.py).
    scope_check: Mapped[bool] = mapped_column(default=True)
    # Most the project's agent runs may cost in total; None = unlimited (see budget.py).
    budget_usd: Mapped[float | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Employee(Base):
    """A virtual employee (see employees.py): an agent with a role of its own that takes a project's
    tasks through an `employee` workflow. It is never deleted, only made inactive: its tasks stay."""

    __tablename__ = "employees"
    __table_args__ = (UniqueConstraint("project_id", "slug"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(64))  # prompts/employees/<role>.md
    instructions: Mapped[str] = mapped_column(Text, default="")  # added to the role's
    connectors: Mapped[list[str]] = mapped_column(default=list)  # names from HARNESS_CONNECTORS
    # Tools that change things, "<connector>.<tool>": "approve" (may propose, a person decides) or "deny".
    # One that isn't listed is denied.
    permissions: Mapped[dict[str, Any]] = mapped_column(default=dict, server_default="{}")
    model: Mapped[str | None] = mapped_column(String(100))  # None = the workflow state's or the default
    # How its connectors are set up for this employee, by connector name (see app/connectors/).
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict, server_default="{}")
    # Messengers colleagues may talk to it through (see app/chat/). None by default.
    chat_channels: Mapped[list[str]] = mapped_column(default=list, server_default="[]")
    active: Mapped[bool] = mapped_column(default=True)  # False: its tasks can't be started
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WorkItem(Base):
    __tablename__ = "work_items"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # epic | story | task
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, default="")
    workflow: Mapped[str] = mapped_column(String(64))
    # Who does it, for `employee` workflows; None for the others. In a process: who does the current
    # step, or did the last one; the engine changes it with the state (Engine._enter).
    employee_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), index=True)
    # None = backlog (not started). Otherwise a state of `workflow`.
    state: Mapped[str | None] = mapped_column(String(64), index=True)
    # Bumped on every transition; steps and answers carry the version they were created
    # for, so a stale or duplicated one can never move the item.
    version: Mapped[int] = mapped_column(default=0)
    branch: Mapped[str | None] = mapped_column(String(200))
    base_branch: Mapped[str | None] = mapped_column(String(200))
    pr_url: Mapped[str | None] = mapped_column(String(500))
    head_sha: Mapped[str | None] = mapped_column(String(40))  # last pushed commit, for CI checks
    # Paths the latest plan names (see scope.py); None = it named none.
    planned_files: Mapped[list[str] | None]
    # The commit under review and the item version that pinned it (see steps._pin).
    review_sha: Mapped[str | None] = mapped_column(String(40))
    review_version: Mapped[int | None]
    # Whether GitHub says the PR conflicts with its base, as of the last poll; None = unknown or no PR.
    pr_conflicts: Mapped[bool | None]
    priority: Mapped[int] = mapped_column(default=0)  # higher runs first
    # Model for every agent step of this item; None = the workflow state's or the default model.
    model: Mapped[str | None] = mapped_column(String(100))
    # Lean context for its agent steps (see settings.lean_context); None = the harness default.
    lean_context: Mapped[bool | None]
    # Most the item's runs and those of its descendants may cost; None = unlimited.
    budget_usd: Mapped[float | None]
    # Ids of items that must succeed before this one can be started.
    blocked_by: Mapped[list[str]] = mapped_column(default=list)
    # Start by itself from the backlog as soon as every blocker has succeeded (see Engine.start_when_ready).
    auto_start: Mapped[bool] = mapped_column(default=False)
    # Claude session per role, so a role can resume its own context on the next visit.
    sessions: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # Where the item came from, e.g. {"issue": 42} for a GitHub issue.
    source: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (UniqueConstraint("item_id", "version"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), index=True)
    version: Mapped[int]
    state: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(64))
    employee_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"))  # who it ran as, if anybody
    task_id: Mapped[str] = mapped_column(String(32))  # harness task in Redis (events, stream)
    status: Mapped[str] = mapped_column(String(16), default="running")
    verdict: Mapped[str | None] = mapped_column(String(64))
    cost_usd: Mapped[float | None]
    model: Mapped[str | None] = mapped_column(String(100))  # the model the run used
    # Tokens over the run's API requests (cache reads re-read the context on every request, so a long
    # session costs more per turn), the context its last request read, and its failed tool calls.
    input_tokens: Mapped[int | None]
    cache_read_tokens: Mapped[int | None]
    cache_write_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    context_tokens: Mapped[int | None]
    failed_tools: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None]


class Artifact(Base):
    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id"))
    name: Mapped[str] = mapped_column(String(100))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class HumanRequest(Base):
    __tablename__ = "human_requests"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), index=True)
    version: Mapped[int]
    state: Mapped[str] = mapped_column(String(64))
    question: Mapped[str] = mapped_column(Text)
    options: Mapped[list[str]]
    answer: Mapped[str | None] = mapped_column(String(64), index=True)
    comment: Mapped[str | None] = mapped_column(Text)
    answered_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    answered_at: Mapped[datetime | None]


class ItemEvent(Base):
    __tablename__ = "item_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), index=True)
    from_state: Mapped[str | None] = mapped_column(String(64))
    to_state: Mapped[str] = mapped_column(String(64))
    verdict: Mapped[str | None] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(100))
    at: Mapped[datetime] = mapped_column(default=utcnow)


class TaskTranscript(Base):
    """Archive of a harness task: Redis drops it after `result_ttl_seconds`, `Run.task_id` does not."""

    __tablename__ = "task_transcripts"

    task_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id"), index=True)
    task: Mapped[dict[str, Any]]  # TaskInfo as JSON
    events: Mapped[list[dict[str, Any]]]  # [{"id", "type", "data"}] in stream order
    archived_at: Mapped[datetime] = mapped_column(default=utcnow)


class Note(Base):
    """One piece of a project's memory (see memory.py). Agents propose, people approve: only
    `active` notes reach agent prompts."""

    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    # Whose memory it is; None = the whole project's.
    employee_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    # Free-form labels (language, area, kind of lesson); copying between projects selects by them.
    tags: Mapped[list[str]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)  # proposed | active | archived
    created_by: Mapped[str] = mapped_column(String(100))  # user | agent:<role> | copy:<project slug>
    # The story whose agent proposed it; cleared when that story is deleted.
    source_item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"))
    # The note it was copied from (the first one, through chains of copies).
    origin_note_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class Contact(Base):
    """A person who writes to a project's employees in a messenger (see app/chat/)."""

    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("project_id", "channel", "external_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    channel: Mapped[str] = mapped_column(String(40))  # the messenger, e.g. telegram
    external_id: Mapped[str] = mapped_column(String(100))  # the person's id there
    name: Mapped[str] = mapped_column(String(100))
    language: Mapped[str] = mapped_column(String(10), default="")
    # A customer rather than a colleague. Nothing sets it yet: invites are for colleagues.
    external: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("employee_id", "contact_id"),
        # A chat leads to one employee at a time.
        Index(
            "ix_conversations_active_chat", "channel", "chat_id", unique=True,
            postgresql_where=text("active"), sqlite_where=text("active"),
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"))
    contact_id: Mapped[str] = mapped_column(ForeignKey("contacts.id"))
    channel: Mapped[str] = mapped_column(String(40))
    chat_id: Mapped[str] = mapped_column(String(100))
    active: Mapped[bool] = mapped_column(default=True)  # False: the bot ignores the person here
    session_id: Mapped[str | None] = mapped_column(String(100))  # the agent's, to continue
    context_tokens: Mapped[int | None]  # what the session's last request read
    topic_from: Mapped[datetime | None]  # /new: earlier messages are left out of new sessions
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (UniqueConstraint("conversation_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"))
    direction: Mapped[str] = mapped_column(String(3))  # in: from the person | out: from the employee
    external_id: Mapped[str | None] = mapped_column(String(100))  # in: the messenger's id
    text: Mapped[str] = mapped_column(Text)
    task_id: Mapped[str | None] = mapped_column(String(32))  # out: the harness task that wrote it
    cost_usd: Mapped[float | None]  # out: of the turn, on its first message
    attempts: Mapped[int] = mapped_column(default=0)  # in: turns begun | out: attempts to send
    next_attempt_at: Mapped[datetime | None]  # out: None = sent or given up
    error: Mapped[str | None] = mapped_column(String(200))
    # out: written by the harness about this action, not by the employee
    action_id: Mapped[str | None] = mapped_column(ForeignKey("employee_actions.id"))
    # Goes out with the buttons that decide the action, as far as its status allows by then.
    buttons: Mapped[bool] = mapped_column(default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    handled_at: Mapped[datetime | None]  # in: answered | out: sent


class EmployeeAction(Base):
    """Something an employee proposed to change outside the harness, and the journal of what became of
    it (see approvals.py). Rows are never deleted; `args` never change."""

    __tablename__ = "employee_actions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"))  # who proposed it
    # Where it was proposed and its result goes: a task or a chat. Cleared if the task is deleted.
    item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"), index=True)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id"), index=True)
    step: Mapped[int]  # the item's version, or the id of the first message of the chat turn
    connector: Mapped[str] = mapped_column(String(40))
    tool: Mapped[str] = mapped_column(String(40))
    args: Mapped[dict[str, Any]]
    digest: Mapped[str] = mapped_column(String(64))  # of connector, tool and args: what a person approves
    # What had been read in its task or chat by then (provenance.before). None: proposed before that was noted.
    sources: Mapped[list[dict[str, Any]] | None]
    # The same call in a step that runs again finds this row instead of adding one. None = withdrawn.
    dedup_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    # pending → approved → executing → done | failed | unknown; pending → rejected | expired | withdrawn
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    seen_status: Mapped[str | None] = mapped_column(String(16))  # chat: the last status its agent was told
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]  # pending: decide by | approved: begin by
    decided_by: Mapped[str | None] = mapped_column(String(200))
    decided_at: Mapped[datetime | None]
    comment: Mapped[str | None] = mapped_column(Text)  # why it was rejected or withdrawn
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    result: Mapped[str | None] = mapped_column(Text)
    # A person who found out what became of an `unknown` one.
    resolved_by: Mapped[str | None] = mapped_column(String(200))
    resolved_at: Mapped[datetime | None]


class EmployeeRead(Base):
    """Something an employee's agent read through a connector (see provenance.py): where it came from,
    not what it said. Goes with its task."""

    __tablename__ = "employee_reads"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"))
    item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"), index=True)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id"), index=True)
    step: Mapped[int]  # as EmployeeAction.step
    connector: Mapped[str] = mapped_column(String(40))
    tool: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(Text)  # these four: connectors.Source
    outside: Mapped[bool]
    ref: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class EffectReceipt(Base):
    """Proof that an action took effect outside the harness (see approvals.py). Only ever added: triggers
    made by migration 0017 refuse changes. More than one only if an answer came after a person's word."""

    __tablename__ = "effect_receipts"
    __table_args__ = (UniqueConstraint("action_id", "source"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    action_id: Mapped[str] = mapped_column(ForeignKey("employee_actions.id"))
    digest: Mapped[str] = mapped_column(String(64))  # the action's: what was approved
    source: Mapped[str] = mapped_column(String(16))  # response | lookup | person
    by: Mapped[str | None] = mapped_column(String(200))  # the person
    ref: Mapped[str | None] = mapped_column(Text)  # what was created or changed, as the outside system names it
    version: Mapped[str | None] = mapped_column(Text)  # of it, after the change
    exact: Mapped[bool] = mapped_column(default=True)  # False: it fits, but may be somebody else's doing
    text: Mapped[str] = mapped_column(Text, default="")
    observed_at: Mapped[datetime] = mapped_column(default=utcnow)


class Schedule(Base):
    """Regular work of an employee (`time` on `weekdays`), a single run (`at`), or one per new mail."""

    __tablename__ = "schedules"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    # Who does the work; of a process, who does its first step.
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"))
    workflow: Mapped[str | None] = mapped_column(String(64))  # the process each run starts; None = duty
    # Where the employee answers; None = each run is a task on the board.
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id"))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, default="")
    time: Mapped[str | None] = mapped_column(String(5))  # HH:MM in `timezone`
    weekdays: Mapped[list[int]] = mapped_column(JSON, default=list)  # 0 = Monday
    at: Mapped[datetime | None]
    on_mail: Mapped[bool] = mapped_column(default=False, server_default=false())  # instead of times: new letters
    mail_cursor: Mapped[str | None] = mapped_column(String(40))  # how far the mail has been looked at
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    budget_usd: Mapped[float] = mapped_column(default=1.0)  # of one run
    active: Mapped[bool] = mapped_column(default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(index=True)  # None = paused or over
    last_run_at: Mapped[datetime | None]
    last_item_id: Mapped[str | None] = mapped_column(String(32))  # no foreign key: the task may be deleted
    last_note: Mapped[str | None] = mapped_column(String(200))  # why the last run was skipped
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WebhookDelivery(Base):
    """Outbox of the outgoing webhook and the notification channels (see notify.py): a row per event
    and recipient. The payload is a snapshot, with no link to the item: the event is still delivered
    if the item is deleted meanwhile."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    channel: Mapped[str] = mapped_column(String(40), default="webhook", server_default="webhook")
    recipient: Mapped[str] = mapped_column(String(200), default="", server_default="")  # "" = the webhook's URL
    payload: Mapped[dict[str, Any]]
    attempts: Mapped[int] = mapped_column(default=0)
    # None = nothing more to do: delivered, or given up (`delivered_at` is None then).
    next_attempt_at: Mapped[datetime | None] = mapped_column(index=True)
    last_error: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    delivered_at: Mapped[datetime | None]


class StoredSecret(Base):
    """A secret saved on the board, encrypted with HARNESS_SECRETS_KEY (see app/stored_secrets.py)."""

    __tablename__ = "stored_secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    hint: Mapped[str] = mapped_column(String(8))  # its last characters, to tell which one is saved
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class Database:
    def __init__(self, url: str):
        self.engine = create_async_engine(url)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def create_all(self) -> None:
        # Tests only: real databases get their schema from migrations/ (python -m app.migrate).
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions() as s:
            yield s

    async def ping(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self.engine.dispose()
