"""Schedules on new mail: what starts an employee, and that nothing else does."""

import pytest
from sqlalchemy import select, update

from app import schedules, toolbox
from app.connectors.mail import Mail, MailSettings
from app.db import Employee, Project, Schedule, WorkItem
from app.scheduler import PAUSED, Scheduler
from tests.test_employees import hire
from tests.test_engine import Factory
from tests.test_mail import server  # noqa: F401 (a fixture)


def letter(sender: str, extra: str = "") -> bytes:
    return f"From: {sender}\r\nTo: team@example.com\r\nSubject: Hi\r\n{extra}\r\nHello\r\n".encode()


@pytest.fixture
def connector(monkeypatch):
    mail = Mail(MailSettings(address="team@example.com", password="abcdefgh", project="office", _env_file=None))
    monkeypatch.setitem(toolbox.plugins, "mail", mail)
    return mail


class Watcher:
    def __init__(self, db, store):
        self.db = db
        self.engine = Factory(db, store, gh=None, runner=None).engine

    async def open(self, **rules):
        self.employee_id, _ = await hire(self.db)
        async with self.db.session() as s:
            employee = await s.get_one(Employee, self.employee_id)
            employee.connectors, employee.settings = ["mail"], {"mail": rules}
            (await s.get_one(Project, employee.project_id)).slug = "office"
            schedule = Schedule(
                project_id=employee.project_id, employee_id=employee.id, title="Mail", body="Answer", on_mail=True,
                weekdays=[], timezone="UTC", budget_usd=0.5,
            )
            s.add(schedule)
            await s.commit()
            self.id = schedule.id
        return self

    async def check(self) -> list[str]:
        return await schedules.check_mail(self.engine)

    async def tasks(self) -> list[WorkItem]:
        async with self.db.session() as s:
            rows = await s.scalars(select(WorkItem).order_by(WorkItem.created_at))
            return [i for i in rows if (i.source or {}).get("schedule")]

    async def schedule(self) -> Schedule:
        async with self.db.session() as s:
            return await s.get_one(Schedule, self.id)


@pytest.fixture
async def watcher(db, store, server, connector):  # noqa: F811
    return await Watcher(db, store).open()


async def test_only_letters_that_arrive_afterwards_start_the_employee(watcher, server):  # noqa: F811
    assert await watcher.check() == []  # the letter that was there is not new
    assert await watcher.check() == []
    server.letters[2] = letter("carol@example.com")
    server.letters[3] = letter("dan@example.com")
    assert await watcher.check() == [watcher.id]
    assert await watcher.check() == []
    (task,) = await watcher.tasks()
    assert task.body.startswith("Answer\n\n") and "7-2, 7-3." in task.body
    assert (task.state, task.budget_usd) == ("work", 0.5)
    assert all(readonly for _, readonly in server.selected)


@pytest.mark.parametrize(
    "rules, sender, extra, wakes",
    [
        ({"allowed": ["carol@example.com"]}, "carol@example.com", "", True),
        ({"allowed": ["carol@example.com"]}, "Carol <CAROL@example.com>", "", True),
        ({"allowed": ["carol@example.com"]}, "dan@example.com", "", False),
        ({"allowed": ["example.org"]}, "dan@example.org", "", True),
        ({"allowed": ["example.org"]}, "dan@sub.example.org", "", False),
        ({"blocked": ["dan@example.com"]}, "dan@example.com", "", False),
        ({"allowed": ["example.com"]}, "carol@example.com, eve@evil.test", "", False),
        ({}, "team@example.com", "", False),  # its own
        ({}, "news@example.com", "List-Id: <news.example.com>\r\n", False),
        ({"skip_automated": False}, "news@example.com", "List-Id: <news.example.com>\r\n", True),
    ],
)
async def test_the_employees_rules_decide_which_letters_start_it(
    db, store, server, connector, rules, sender, extra, wakes  # noqa: F811
):
    watcher = await Watcher(db, store).open(**rules)
    await watcher.check()
    server.letters[2] = letter(sender, extra)
    assert await watcher.check() == ([watcher.id] if wakes else [])
    assert len(await watcher.tasks()) == wakes
    assert (await watcher.schedule()).mail_cursor == "7:2"  # looked at either way


async def test_letters_wait_while_agents_are_paused(watcher, server, store):  # noqa: F811
    watcher.engine.scheduler = Scheduler(store.r, lambda *a, **kw: None)
    await store.r.set(PAUSED, "lunch")
    await watcher.check()  # where to look from is marked all the same
    server.letters[2] = letter("carol@example.com")
    assert await watcher.check() == []
    assert (await watcher.schedule()).mail_cursor == "7:1"
    await store.r.delete(PAUSED)
    watcher.engine.scheduler = None
    assert await watcher.check() == [watcher.id]


async def test_letters_wait_while_the_employee_is_inactive(watcher, server, db):  # noqa: F811
    await watcher.check()
    server.letters[2] = letter("carol@example.com")
    async with db.session() as s:
        await s.execute(update(Employee).values(active=False))
        await s.commit()
    assert await watcher.check() == []
    assert (await watcher.schedule()).last_note == "the employee is inactive"
    async with db.session() as s:
        await s.execute(update(Employee).values(active=True))
        await s.commit()
    assert await watcher.check() == [watcher.id]
    assert (await watcher.schedule()).last_note is None


async def test_a_mailbox_that_cannot_be_read_is_noted_and_tried_again(watcher, server):  # noqa: F811
    await watcher.check()
    server.letters[2] = letter("carol@example.com")
    server.password = "changed"
    assert await watcher.check() == []
    assert "refused the login" in (await watcher.schedule()).last_note
    server.password = "abcdefgh"
    assert await watcher.check() == [watcher.id]


def test_api_watches_mail_and_forgets_what_came_during_a_pause(client, connector):
    client.post("/projects", json={"slug": "office"})
    anna = {"slug": "anna", "name": "Anna", "role": "sales"}
    employee = client.post("/projects/office/employees", json=anna).json()
    body = {"employee": "anna", "title": "Mail", "on_mail": True}
    assert client.post("/projects/office/schedules", json=body).status_code == 422  # no mail connector
    client.patch(f"/employees/{employee['id']}", json={"connectors": ["mail"]})
    assert client.post("/projects/office/schedules", json=body | {"time": "09:00"}).status_code == 422
    r = client.post("/projects/office/schedules", json=body)
    assert r.status_code == 201, r.text
    assert r.json()["on_mail"] and r.json()["next_run_at"] is None
    url = f"/schedules/{r.json()['id']}"
    assert client.patch(url, json={"active": False}).status_code == 200
    assert client.patch(url, json={"active": True}).json()["next_run_at"] is None
    timed = client.patch(url, json={"time": "09:00"}).json()
    assert not timed["on_mail"] and timed["next_run_at"]
