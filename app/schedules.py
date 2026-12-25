"""Schedules: work an employee gets without anybody asking: at a set time, daily or once, or on new mail.

A schedule fires as a task on the board or, if it names a conversation, as a message the employee
answers in that chat. Beat calls `tick` every few seconds. Firing claims the due time and stores the
task or message in one transaction, so a crash or a second beat can neither lose nor double a run.

After an outage only the last missed run happens, late; if the next one is nearer than that one, it is
skipped too. While agents are paused or a limit is reached nothing fires: the run stays due.

A schedule `on_mail` has no times. Beat calls `check_mail`, which asks the mail connector, not a model, what
has arrived since the schedule's `mail_cursor`, under the employee's own rules. The cursor moves in the same
transaction that stores the run; while a run can't be started it stays, so the letters wait.

A schedule with a `workflow` starts that process of several employees (see workflow.py) instead of giving
one employee a task. It is skipped while an employee the process needs is missing or inactive.
"""

import asyncio
import logging
from datetime import UTC, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import func, select, update

from . import toolbox
from .board_api.deps import Db, Eng, _project
from .board_api.schemas import Orm
from .connectors import Scope, ToolError
from .db import ChatMessage, Contact, Conversation, Employee, Project, Schedule, WorkItem, aware, new_id, utcnow
from .engine import Engine, EngineError

log = logging.getLogger(__name__)
router = APIRouter()

WORKFLOW = "duty"
MAX_OPEN_TASKS = 3  # unfinished tasks of one schedule; more would only pile up unread
MESSAGE_PREFIX = "schedule:"  # external_id of the chat messages schedules write
MAIL = "mail"  # the connector `on_mail` schedules watch
MAIL_TIMEOUT_SECONDS = 30


# When


def next_run(schedule: Schedule, after: datetime) -> datetime | None:
    """The first time after `after`, in UTC; None if there is none."""
    if schedule.at is not None:
        at = aware(schedule.at)
        return at if at > after else None
    zone = ZoneInfo(schedule.timezone)
    clock = time.fromisoformat(schedule.time or "")
    day = after.astimezone(zone).date()
    for offset in range(9):  # a week, and room for a day whose time has passed
        candidate = day + timedelta(days=offset)
        if candidate.weekday() not in schedule.weekdays:
            continue
        # Through UTC: a time the clocks skip in spring becomes a real one.
        moment = datetime.combine(candidate, clock, zone).astimezone(UTC)
        if moment > after:
            return moment
    return None


def latest_due(schedule: Schedule, now: datetime) -> datetime:
    """The last of the runs that are due by `now`: after an outage there may be several."""
    due = aware(schedule.next_run_at or now)
    if schedule.at is not None:
        return due
    due = max(due, now - timedelta(days=8))  # the last one is at most a week back
    while (later := next_run(schedule, due)) and later <= now:
        due = later
    return due


# Firing


async def tick(engine: Engine, now: datetime | None = None) -> list[str]:
    """Fire what is due; the ids of the schedules that did."""
    now = now or utcnow()
    await _start_lost(engine)
    async with engine.db.session() as s:
        due = list(
            await s.scalars(select(Schedule.id).where(Schedule.active, Schedule.next_run_at <= now))
        )
    if not due or (engine.scheduler and (await engine.scheduler.capacity())[0] <= 0):
        return []
    fired = []
    for schedule_id in due:
        try:
            if await _fire(engine, schedule_id, now):
                fired.append(schedule_id)
        except Exception:
            log.exception("schedule %s failed to fire", schedule_id)  # it stays due
    return fired


async def _fire(engine: Engine, schedule_id: str, now: datetime) -> bool:
    item_id = None
    async with engine.db.session() as s:
        schedule = await s.get(Schedule, schedule_id)
        if schedule is None or not schedule.active or schedule.next_run_at is None:
            return False
        due, following = latest_due(schedule, now), next_run(schedule, now)
        skip = await _reason_to_skip(engine, s, schedule, due, following, now)
        values = {"next_run_at": following, "active": following is not None, "last_note": skip}
        if not skip:
            values["last_run_at"] = now
            if schedule.conversation_id is None:
                item_id = values["last_item_id"] = new_id()
        claimed = await s.execute(
            update(Schedule)
            .where(Schedule.id == schedule.id, Schedule.active, Schedule.next_run_at == schedule.next_run_at)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:  # somebody else was faster, or a person changed it
            await s.rollback()
            return False
        if skip:
            log.info("schedule %s skipped: %s", schedule.id, skip)
        else:
            _add_run(s, schedule, item_id, due, f"{due:%Y%m%dT%H%M%S}", schedule.body, now)
        await s.commit()
    if item_id:
        await engine.start_when_ready([item_id])
    return not skip


def _add_run(
    s, schedule: Schedule, item_id: str | None, due: datetime, key: str, body: str, now: datetime
) -> None:
    """One run of a schedule: a message in its chat, or else a task with the id `item_id`."""
    if schedule.conversation_id:
        s.add(
            ChatMessage(
                conversation_id=schedule.conversation_id, direction="in", text=body or schedule.title,
                external_id=f"{MESSAGE_PREFIX}{schedule.id}:{key}", created_at=now,
            )
        )
    else:
        day = due.astimezone(ZoneInfo(schedule.timezone)).date()
        s.add(
            WorkItem(
                id=item_id, project_id=schedule.project_id, employee_id=schedule.employee_id, kind="task",
                workflow=schedule.workflow or WORKFLOW, title=f"{schedule.title[:280]} · {day:%d.%m.%Y}", body=body,
                budget_usd=schedule.budget_usd, auto_start=True, source={"schedule": schedule.id},
            )
        )


# New mail


async def check_mail(engine: Engine, now: datetime | None = None) -> list[str]:
    """Start the employees that have new letters; the ids of the schedules that did."""
    now = now or utcnow()
    if MAIL not in toolbox.plugins:
        return []
    async with engine.db.session() as s:
        watching = (await s.execute(
            select(Schedule.id, Schedule.mail_cursor).where(Schedule.active, Schedule.on_mail)
        )).all()
    if watching and engine.scheduler and (await engine.scheduler.capacity())[0] <= 0:
        watching = [w for w in watching if w.mail_cursor is None]  # marking where to look from costs nothing
    fired = []
    for schedule_id, _ in watching:
        try:
            if await _look(engine, schedule_id, now):
                fired.append(schedule_id)
        except Exception:
            log.exception("schedule %s: checking the mail failed", schedule_id)
    return fired


async def _look(engine: Engine, schedule_id: str, now: datetime) -> bool:
    async with engine.db.session() as s:
        schedule = await s.get(Schedule, schedule_id)
        if schedule is None or not schedule.active or not schedule.on_mail:
            return False
        cursor = schedule.mail_cursor
        employee = await s.get_one(Employee, schedule.employee_id)
        project = await s.get_one(Project, schedule.project_id)
        why = None
        if MAIL not in employee.connectors:
            why = "the employee has no mail connector"
        elif cursor is not None:
            why = await _reason_to_skip(engine, s, schedule)
        scope = Scope(project.slug, employee.slug, settings=employee.settings.get(MAIL, {}))
    letters: list[str] = []
    values: dict = {"last_note": why}
    if not why:  # the mailbox is read outside any transaction
        try:
            async with asyncio.timeout(MAIL_TIMEOUT_SECONDS):
                values["mail_cursor"], letters = await toolbox.plugins[MAIL].new_letters(scope, cursor)  # type: ignore[attr-defined]
        except ToolError as e:
            values["last_note"] = str(e)[:200]
        except Exception as e:
            # Only the type, as for any failing connector.
            log.warning("schedule %s: the mailbox can't be read: %s", schedule_id, type(e).__name__)
            values["last_note"] = f"the mailbox can't be read: {type(e).__name__}"
    item_id = None
    if letters:
        values["last_run_at"] = now
        if schedule.conversation_id is None:
            item_id = values["last_item_id"] = new_id()
    async with engine.db.session() as s:
        unmoved = Schedule.mail_cursor.is_(None) if cursor is None else Schedule.mail_cursor == cursor
        claimed = await s.execute(
            update(Schedule)
            .where(Schedule.id == schedule_id, Schedule.active, Schedule.on_mail, unmoved)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            await s.rollback()
            return False
        if letters:
            found = f"New letters in the mailbox, read them by these ids: {', '.join(letters)}."
            body = f"{schedule.body or schedule.title}\n\n{found}"
            _add_run(s, schedule, item_id, now, f"mail-{values['mail_cursor']}", body, now)
        await s.commit()
    if item_id:
        await engine.start_when_ready([item_id])
    return bool(letters)


async def _reason_to_skip(
    engine: Engine, s, schedule: Schedule, due: datetime | None = None, following: datetime | None = None,
    now: datetime | None = None,
) -> str | None:
    if due and following and now and following - now < now - due:
        return "missed while the factory was down; the next run is near"
    employee = await s.get_one(Employee, schedule.employee_id)
    if schedule.workflow:
        try:
            problem = await engine.cast_problem(s, engine.workflow(schedule.workflow), schedule.project_id)
        except EngineError as e:  # its file is gone
            problem = str(e)
        if problem:
            return problem[:200]
    elif not employee.active:
        return "the employee is inactive"
    if schedule.conversation_id:
        conversation = await s.get_one(Conversation, schedule.conversation_id)
        if not conversation.active:
            return "the chat is closed"
        if conversation.channel not in employee.chat_channels:
            return "chat is turned off for the employee"
        waiting = await s.scalar(
            select(func.count()).select_from(ChatMessage).where(
                ChatMessage.conversation_id == schedule.conversation_id,
                ChatMessage.external_id.startswith(f"{MESSAGE_PREFIX}{schedule.id}:"),
                ChatMessage.handled_at.is_(None),
            )
        )
        return "the previous run has not been answered yet" if waiting else None
    finished = engine.states_where(lambda st: bool(st.terminal))
    # By project: the employee of a process's task changes from step to step.
    query = select(WorkItem.source).where(WorkItem.project_id == schedule.project_id)
    if finished is not None:
        query = query.where(WorkItem.state.is_(None) | ~finished)
    open_tasks = sum((source or {}).get("schedule") == schedule.id for source in await s.scalars(query))
    if open_tasks >= MAX_OPEN_TASKS:
        return f"{open_tasks} earlier tasks of this schedule are not finished"
    return None


async def _start_lost(engine: Engine) -> None:
    """Tasks stored by a process that died before it started them. `version` 0: never started, so
    one that a person put back into the backlog stays there."""
    async with engine.db.session() as s:
        lost = list(
            await s.scalars(
                select(WorkItem.id)
                .join(Schedule, Schedule.last_item_id == WorkItem.id)
                .where(WorkItem.state.is_(None), WorkItem.version == 0, WorkItem.auto_start)
            )
        )
    if lost:
        await engine.start_when_ready(lost)


# API

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=280)]
Clock = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
MAX_BODY = 20_000


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("timezone", check_fields=False)
    @classmethod
    def _zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError):
            raise ValueError("unknown time zone, use a name like Europe/Moscow") from None
        return value

    @field_validator("weekdays", check_fields=False)
    @classmethod
    def _days(cls, value: list[int]) -> list[int]:
        if not value or not set(value) <= set(range(7)):
            raise ValueError("weekdays are numbers from 0 (Monday) to 6 (Sunday), at least one")
        return sorted(set(value))


class ScheduleIn(_Fields):
    employee: str | None = Field(default=None, description="Slug; left out for a process")
    workflow: str | None = Field(
        default=None, description="Instead of `employee`: a process of several (GET /projects/{slug}/processes)"
    )
    title: Title
    body: str = Field(default="", max_length=MAX_BODY, description="What to do, as in a task")
    time: Clock | None = Field(default=None, description="HH:MM for a recurring schedule")
    weekdays: list[int] = Field(default=[0, 1, 2, 3, 4, 5, 6], description="0 is Monday")
    at: AwareDatetime | None = Field(default=None, description="Instead of `time`: once, at this moment")
    on_mail: bool = Field(default=False, description="Instead of `time`: whenever new letters arrive")
    timezone: str = Field(default="UTC", description="IANA name; `time` and `weekdays` are in it")
    conversation_id: str | None = Field(default=None, description="Answer in this chat instead of a task")
    budget_usd: float = Field(default=1.0, gt=0, description="Most one run may cost")


class SchedulePatch(_Fields):
    """Fields left out stay. `time` makes it recurring, `at` a single run; either ends watching the mail."""

    title: Title = Field(default=None)
    body: str = Field(default=None, max_length=MAX_BODY)
    time: Clock = Field(default=None)
    weekdays: list[int] = Field(default=None)
    at: AwareDatetime = Field(default=None)
    timezone: str = Field(default=None)
    budget_usd: float = Field(default=None, gt=0)
    active: bool = Field(default=None)


class ScheduleOut(Orm):
    id: str
    employee_id: str  # of a process: who does its first step
    workflow: str | None  # the process it starts; null = a task of the employee
    conversation_id: str | None
    title: str
    body: str
    time: str | None
    weekdays: list[int]
    at: datetime | None
    on_mail: bool
    timezone: str
    budget_usd: float
    active: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_item_id: str | None
    last_note: str | None  # why the last run was skipped
    created_at: datetime


def _refuse(why: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, why)


def _plan(schedule: Schedule) -> None:
    if schedule.on_mail:
        schedule.next_run_at = None
        return
    schedule.next_run_at = next_run(schedule, utcnow()) if schedule.active else None
    if schedule.active and schedule.next_run_at is None:
        raise _refuse("this time has passed")


@router.get("/projects/{slug}/schedules")
async def list_schedules(slug: str, db: Db) -> list[ScheduleOut]:
    project = await _project(db, slug)
    async with db.session() as s:
        rows = await s.scalars(
            select(Schedule).where(Schedule.project_id == project.id).order_by(Schedule.created_at)
        )
        return [ScheduleOut.model_validate(r) for r in rows]


@router.post("/projects/{slug}/schedules", status_code=status.HTTP_201_CREATED)
async def create_schedule(slug: str, body: ScheduleIn, db: Db, engine: Eng) -> ScheduleOut:
    """Give an employee regular work (`time`, `weekdays`), a single reminder (`at`) or the mail to watch
    (`on_mail`), or start a process of several employees (`workflow`) at set times."""
    project = await _project(db, slug)
    if (body.time is not None) + (body.at is not None) + body.on_mail != 1:
        raise _refuse("give one of time (recurring), at (once) or on_mail")
    if (body.employee is None) == (body.workflow is None):
        raise _refuse("give either employee or workflow (a process)")
    async with db.session() as s:
        first = body.employee
        if body.workflow:
            first = await _first_of_process(engine, s, project.id, body)
        employee = await s.scalar(select(Employee).where(Employee.project_id == project.id, Employee.slug == first))
        if employee is None:
            raise _refuse(f"no employee {first!r} in this project")
        if body.on_mail:
            mail = toolbox.plugins.get(MAIL)
            if mail is None or MAIL not in employee.connectors or not mail.serves(slug):  # type: ignore[attr-defined]
                raise _refuse("this employee has no mailbox to watch")
        if body.conversation_id:
            allowed = await s.scalar(
                select(Conversation.id)
                .join(Contact, Contact.id == Conversation.contact_id)
                .where(
                    Conversation.id == body.conversation_id, Conversation.employee_id == employee.id,
                    Conversation.active, Contact.external.is_(False),
                    Conversation.channel.in_(employee.chat_channels),
                )
            )
            if allowed is None:
                raise _refuse("no open chat of this employee with that id")
        schedule = Schedule(
            project_id=project.id, employee_id=employee.id, active=True, **body.model_dump(exclude={"employee"})
        )
        schedule.at = schedule.at and schedule.at.astimezone(UTC)
        _plan(schedule)
        s.add(schedule)
        await s.commit()
        return ScheduleOut.model_validate(schedule)


async def _first_of_process(engine: Engine, s, project_id: str, body: ScheduleIn) -> str | None:
    """The slug of the employee who begins the process; refuses one that could not start."""
    if body.conversation_id or body.on_mail:
        raise _refuse("a process makes tasks at set times: it can't answer in a chat or watch the mail")
    try:
        wf = engine.workflow(body.workflow or "")
    except EngineError as e:
        raise _refuse(str(e)) from None
    if not wf.is_process:
        raise _refuse(f"workflow {wf.name!r} is not a process: give an employee instead")
    if problem := await engine.cast_problem(s, wf, project_id):
        raise _refuse(problem)
    return wf.states[wf.initial].employee


@router.patch("/schedules/{schedule_id}")
async def update_schedule(schedule_id: str, body: SchedulePatch, db: Db) -> ScheduleOut:
    """Change or pause (`active: false`) a schedule. Runs missed during a pause are not made up for."""
    fields = body.model_dump(exclude_unset=True)
    if "time" in fields and "at" in fields:
        raise _refuse("give either time (recurring) or at (once)")
    if "time" in fields:
        fields["at"] = None
    elif "at" in fields:
        fields |= {"time": None, "at": fields["at"].astimezone(UTC)}
    async with db.session() as s:
        schedule = await _get(s, schedule_id)
        if fields.get("active") and not schedule.active:
            schedule.mail_cursor = None  # as with times, what came during the pause is not made up for
        if fields.keys() & {"time", "at"}:
            schedule.on_mail = False
        for field, value in fields.items():
            setattr(schedule, field, value)
        if fields.keys() & {"time", "weekdays", "at", "timezone", "active"}:
            _plan(schedule)
        await s.commit()
        return ScheduleOut.model_validate(schedule)


@router.delete("/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_schedule(schedule_id: str, db: Db) -> None:
    """Tasks and messages it has made stay."""
    async with db.session() as s:
        await s.delete(await _get(s, schedule_id))
        await s.commit()


async def _get(s, schedule_id: str) -> Schedule:
    # Locked, so that an edit and a firing don't overwrite each other's next_run_at.
    schedule = await s.get(Schedule, schedule_id, with_for_update=True)
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")
    return schedule
