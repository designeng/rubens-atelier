"""Schedules: when they are due, that each run happens once, and where its work goes."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app import schedules
from app.db import ChatMessage, Conversation, Employee, Project, Schedule, WorkItem, aware, utcnow
from app.scheduler import PAUSED, Scheduler
from tests.test_chat import Chat
from tests.test_employees import hire
from tests.test_engine import Factory

DAILY = [0, 1, 2, 3, 4, 5, 6]


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def daily(**kw) -> Schedule:
    return Schedule(**({"time": "09:00", "weekdays": DAILY, "timezone": "Europe/Berlin", "at": None} | kw))


@pytest.mark.parametrize(
    "schedule, after, expected",
    [
        (daily(), "2026-12-24T07:00", "2026-12-24T08:00"),
        (daily(), "2026-12-24T08:00", "2026-12-25T08:00"),  # strictly after
        (daily(weekdays=[0]), "2026-12-24T07:00", "2026-12-28T08:00"),
        (daily(weekdays=[3]), "2026-12-24T09:00", "2026-12-31T08:00"),
        (daily(), "2026-03-28T09:00", "2026-03-29T07:00"),  # summer time has begun
        (daily(time="02:30"), "2026-03-28T12:00", "2026-03-29T01:30"),  # the clocks skip 02:30
        (daily(time=None, at=at("2026-12-25T10:00")), "2026-12-24T07:00", "2026-12-25T10:00"),
        (daily(time=None, at=at("2026-12-25T10:00")), "2026-12-25T10:00", None),
    ],
)
def test_next_run_follows_the_local_clock(schedule, after, expected):
    assert schedules.next_run(schedule, at(after)) == (expected and at(expected))


class Desk:
    """An employee with a schedule, and the factory that does its tasks."""

    def __init__(self, db, store):
        self.db, self.store = db, store
        self.factory = Factory(db, store, gh=None, runner=None)

    async def open(self, **kw):
        self.employee_id, _ = await hire(self.db)
        await self.add(**kw)
        return self

    async def add(self, **kw):
        async with self.db.session() as s:
            employee = await s.get_one(Employee, self.employee_id)
            fields = {
                "title": "Digest", "body": "Sum up", "time": "09:00", "weekdays": DAILY, "timezone": "UTC",
                "next_run_at": at("2026-12-24T09:00"), "budget_usd": 0.5,
            }
            schedule = Schedule(project_id=employee.project_id, employee_id=employee.id, **(fields | kw))
            s.add(schedule)
            await s.commit()
            self.id = schedule.id

    async def tick(self, now: str) -> list[str]:
        return await schedules.tick(self.factory.engine, at(now))

    async def tasks(self) -> list[WorkItem]:
        async with self.db.session() as s:
            rows = await s.scalars(select(WorkItem).order_by(WorkItem.created_at))
            return [i for i in rows if (i.source or {}).get("schedule")]

    async def schedule(self) -> Schedule:
        async with self.db.session() as s:
            return await s.get_one(Schedule, self.id)

    async def set(self, model, **kw):
        async with self.db.session() as s:
            await s.execute(update(model).values(**kw))
            await s.commit()


@pytest.fixture
async def desk(db, store):
    return await Desk(db, store).open()


async def test_a_due_schedule_starts_one_task(desk):
    assert await desk.tick("2026-12-24T08:59") == []
    assert await desk.tick("2026-12-24T09:00") == [desk.id]
    assert await desk.tick("2026-12-24T09:01") == []
    (task,) = await desk.tasks()
    assert (task.title, task.body, task.state) == ("Digest · 24.12.2026", "Sum up", "work")
    assert (task.employee_id, task.budget_usd) == (desk.employee_id, 0.5)
    schedule = await desk.schedule()
    assert aware(schedule.next_run_at) == at("2026-12-25T09:00") and schedule.last_item_id == task.id


async def test_two_beats_at_once_make_one_task(desk):
    now = at("2026-12-24T09:00")
    beats = (schedules._fire(desk.factory.engine, desk.id, now) for _ in range(4))
    await asyncio.gather(*beats, return_exceptions=True)
    assert len(await desk.tasks()) == 1


async def test_after_an_outage_a_missed_run_happens_once(desk):
    assert await desk.tick("2026-12-26T12:00") == [desk.id]  # two days down
    (task,) = await desk.tasks()
    assert task.title == "Digest · 26.12.2026"


async def test_a_missed_run_is_skipped_when_the_next_is_near(desk):
    assert await desk.tick("2026-12-25T08:00") == []
    assert await desk.tasks() == []
    schedule = await desk.schedule()
    assert "missed" in schedule.last_note and aware(schedule.next_run_at) == at("2026-12-25T09:00")
    assert await desk.tick("2026-12-25T09:00") == [desk.id]
    assert (await desk.schedule()).last_note is None


async def test_a_single_run_is_over_once_done_however_late(desk):
    await desk.set(Schedule, time=None, at=at("2026-12-24T09:00"))
    assert await desk.tick("2026-12-30T09:00") == [desk.id]
    schedule = await desk.schedule()
    assert not schedule.active and schedule.next_run_at is None
    assert await desk.tick("2026-12-31T09:00") == []


async def test_a_task_whose_start_was_lost_is_started_later(desk, monkeypatch):
    async def dies(ids):
        raise RuntimeError

    with monkeypatch.context() as m:
        m.setattr(desk.factory.engine, "start_when_ready", dies)
        await desk.tick("2026-12-24T09:00")
    (task,) = await desk.tasks()
    assert task.state is None
    await desk.tick("2026-12-24T09:01")
    (task,) = await desk.tasks()
    assert task.state == "work"


async def test_unread_tasks_do_not_pile_up(desk):
    for day in (24, 25, 26):
        assert await desk.tick(f"2026-12-{day}T09:00") == [desk.id]
    assert await desk.tick("2026-12-27T09:00") == []
    assert "3 earlier tasks" in (await desk.schedule()).last_note
    await desk.factory.engine.cancel((await desk.tasks())[0].id)
    assert await desk.tick("2026-12-28T09:00") == [desk.id]


async def test_nothing_fires_while_agents_are_paused_or_the_employee_is_inactive(desk):
    desk.factory.engine.scheduler = Scheduler(desk.store.r, desk.factory.enqueue)
    await desk.store.r.set(PAUSED, "lunch")
    assert await desk.tick("2026-12-24T09:00") == []
    assert aware((await desk.schedule()).next_run_at) == at("2026-12-24T09:00")  # still due
    await desk.store.r.delete(PAUSED)
    await desk.set(Employee, active=False)
    assert await desk.tick("2026-12-24T09:00") == []
    assert (await desk.schedule()).last_note == "the employee is inactive"


# In a chat


async def test_a_schedule_can_answer_in_a_chat(db, store):
    chat = Chat(db, store)
    await chat.invite(await chat.hire())
    chat.messenger.texts()
    (conversation,) = await chat.all(Conversation)
    engine = Factory(db, store, gh=None, runner=None).engine
    async with db.session() as s:
        project = await s.scalar(select(Project))
        s.add(
            Schedule(
                project_id=project.id, employee_id=conversation.employee_id, conversation_id=conversation.id,
                title="Digest", body="Sum up", time="09:00", weekdays=DAILY, timezone="UTC", budget_usd=0.2,
                next_run_at=at("2026-12-24T09:00"),
            )
        )
        await s.commit()
    assert len(await schedules.tick(engine, at("2026-12-24T09:00"))) == 1
    assert await schedules.tick(engine, at("2026-12-24T09:01")) == []
    assert await schedules.tick(engine, at("2026-12-25T09:00")) == []  # yesterday's is not answered yet
    assert await chat.settle() == ["It costs 10 euros."]
    (spec,) = chat.agent.specs
    assert "<scheduled_task" in spec.prompt and "Sum up" in spec.prompt and spec.max_budget_usd == 0.2
    assert len(await chat.all(ChatMessage)) == 2

    async with db.session() as s:
        await s.execute(update(Conversation).values(active=False))
        await s.commit()
    assert await schedules.tick(engine, at("2026-12-26T09:00")) == []
    (schedule,) = await chat.all(Schedule)
    assert schedule.last_note == "the chat is closed"

    async with db.session() as s:
        await s.execute(update(Conversation).values(active=True))
        await s.execute(update(Employee).values(chat_channels=[]))
        await s.commit()
    assert await schedules.tick(engine, at("2026-12-27T09:00")) == []
    (schedule,) = await chat.all(Schedule)
    assert schedule.last_note == "chat is turned off for the employee"


# API


@pytest.fixture
def office(client):
    client.post("/projects", json={"slug": "office"})
    client.post("/projects/office/employees", json={"slug": "anna", "name": "Anna", "role": "sales"})
    return client


def test_api_creates_changes_and_deletes_a_schedule(office):
    body = {"employee": "anna", "title": "Digest", "time": "09:00", "weekdays": [4, 0, 0], "timezone": "Asia/Tbilisi"}
    r = office.post("/projects/office/schedules", json=body)
    assert r.status_code == 201, r.text
    schedule = r.json()
    assert schedule["weekdays"] == [0, 4] and schedule["next_run_at"]
    url = f"/schedules/{schedule['id']}"
    assert office.patch(url, json={"active": False}).json()["next_run_at"] is None
    assert office.patch(url, json={"active": True}).json()["next_run_at"] == schedule["next_run_at"]
    later = (utcnow() + timedelta(days=2)).isoformat()
    once = office.patch(url, json={"at": later}).json()
    assert once["time"] is None and once["at"] == once["next_run_at"]
    assert len(office.get("/projects/office/schedules").json()) == 1
    assert office.delete(url).status_code == 204
    assert office.get("/projects/office/schedules").json() == []


@pytest.mark.parametrize(
    "bad",
    [
        {"time": None},
        {"at": "2027-01-01T00:00:00Z"},  # both
        {"time": None, "at": "2020-01-01T00:00:00Z"},
        {"time": "25:00"},
        {"weekdays": []},
        {"weekdays": [7]},
        {"timezone": "Mars/Base"},
        {"employee": "bob"},
        {"conversation_id": "nope"},
    ],
)
def test_api_refuses_schedules_that_cannot_work(office, bad):
    body = {"employee": "anna", "title": "Digest", "time": "09:00"} | bad
    assert office.post("/projects/office/schedules", json=body).status_code == 422
