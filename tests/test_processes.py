"""Processes: one item done by several employees in turn (workflows/daily_deals.yaml)."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from app import approvals, schedules, toolbox
from app.connectors import Tool
from app.db import Artifact, Employee, EmployeeAction, Note, Project, Run, Schedule, WorkItem
from app.engine import EngineError
from app.models import FailureReason
from app.runner import AgentOutcome
from app.workflow import Workflow
from tests.test_approvals import call
from tests.test_engine import Factory

ENDS = {"failed": {"terminal": "failed"}, "cancelled": {"terminal": "cancelled"}, "done": {"terminal": "succeeded"}}
SCHEMA = {"type": "object", "properties": {"deal": {"type": "string"}}, "required": ["deal"]}


def process(**states) -> dict:
    return {"name": "p", "employee": True, "initial": "a", "states": states | ENDS}


def step(employee="anna", **more) -> dict:
    return {"agent": "employee", "employee": employee, "task": "Do it", "next": {"done": "done"}, **more}


# The workflow


@pytest.mark.parametrize(
    "bad, why",
    [
        (process(a=step() | {"task": None}), "go together"),
        (process(a=step(next={"done": "b"}), b={"agent": "employee", "next": {"done": "done"}}), "or none does"),
        (process(a=step(employee="../anna")), "pattern"),
        (process(a=step()) | {"employee": False}, "only name employees"),
        (process(a=step(next={"done": "error"}), error=step()), "not a name for a step"),
        (process(a={"human": "?", "options": ["b"], "next": {"b": "b"}}, b=step()), "starts with the step"),
    ],
)
def test_a_process_that_cannot_work_is_refused(bad, why):
    with pytest.raises(ValidationError, match=why):
        Workflow.model_validate(bad)


def test_shipped_workflows_keep_their_kind(db, store):
    workflows = Factory(db, store, gh=None, runner=None).engine.workflows
    assert {n for n, wf in workflows.items() if wf.is_process} == {"daily_deals"}
    deals = workflows["daily_deals"]
    assert deals.cast() == ["anna", "igor"]
    assert deals.redone_from("analyze") == {"analyze", "assess", "propose"}
    assert deals.redone_from("propose") == {"propose"}


# Running one


class Staff:
    """Plays every employee: a session per run, the step's name as the result, and the calls it is told to make."""

    def __init__(self):
        self.specs, self.resumes, self.replies = [], [], []
        self.calls: dict[str, list[tuple[str, dict]]] = {}  # by state
        self.verdicts: dict[str, list] = {}
        self.cost = 0.1

    async def __call__(self, spec, *, cwd, resume, emit):
        state = spec.metadata["state"]
        self.specs.append(spec)
        self.resumes.append(resume)
        session = resume or f"{spec.employee.slug}-{state}-{len(self.specs)}"
        await emit("session", {"session_id": session})
        for name, args in self.calls.pop(state, []):
            self.replies.append(await call(spec.employee, name, args))
        verdict = (self.verdicts.get(state) or ["done"]).pop(0)
        if verdict == "turn_limit":
            return AgentOutcome(session, None, True, cost_usd=self.cost, error="cut", failure=FailureReason.turn_limit)
        notes = [{"title": f"Lesson of {state}", "content": "c"}]
        out = {"verdict": verdict, "summary": f"Result of {state} #{len(self.specs)}", "notes": notes}
        return AgentOutcome(session, "", False, cost_usd=self.cost, num_turns=1, structured_output=out)

    def did(self) -> list[tuple[str, str]]:
        return [(s.employee.slug, s.metadata["state"]) for s in self.specs]

    def last(self, state):
        return next(s for s in reversed(self.specs) if s.metadata["state"] == state)


class Crm:
    name, secret_env = "crm", ()

    def __init__(self):
        self.tools = [
            Tool("find", "Find.", SCHEMA, self.run, "read"),
            Tool("update", "Update.", SCHEMA, self.run, "write"),
            Tool("note", "Note.", SCHEMA, self.run, "write"),
        ]

    async def run(self, scope, args):
        return "ok"


class Desk:
    def __init__(self, db, store):
        self.db, self.staff = db, Staff()
        self.factory = Factory(db, store, gh=None, runner=self.staff)
        self.engine = self.factory.engine

    async def open(self, *, igor=None, workflow="daily_deals", **item):
        both = {"connectors": ["crm"], "role": "sales"}
        async with self.db.session() as s:
            project = Project(slug="office", repo=None)
            s.add(project)
            await s.flush()
            anna = Employee(
                project_id=project.id, slug="anna", name="Anna", instructions="Sign as Anna.",
                model="claude-haiku-5-5", permissions={"crm.update": "approve", "crm.note": "approve"}, **both,
            )
            s.add(anna)
            await s.flush()
            self.project_id, self.ids = project.id, {"anna": anna.id}
            if igor is not False:
                fields = {"permissions": {"crm.note": "approve"}, "instructions": "Be strict."} | both | (igor or {})
                other = Employee(project_id=project.id, slug="igor", name="Igor", **fields)
                s.add(other)
                await s.flush()
                self.ids["igor"] = other.id
            task = WorkItem(project_id=project.id, kind="task", title="Deals", workflow=workflow, **item)
            s.add(task)
            await s.commit()
            self.item_id = task.id
        return self

    async def run(self):
        await self.engine.start(self.item_id)
        await self.factory.drain()

    async def answer(self, option, comment=""):
        request = await self.factory.open_request(self.item_id)
        await self.engine.answer(request.id, option, comment)
        await self.factory.drain()

    async def item(self) -> WorkItem:
        return await self.factory.item(self.item_id)

    async def all(self, model, *where):
        async with self.db.session() as s:
            return list(await s.scalars(select(model).where(*where).order_by(model.created_at)))

    async def actions(self) -> dict[str, str]:
        return {a.args["deal"]: a.status for a in await self.all(EmployeeAction)}

    async def set(self, model, *where, **values):
        async with self.db.session() as s:
            await s.execute(update(model).where(*where).values(**values))
            await s.commit()


@pytest.fixture
def crm(monkeypatch):
    monkeypatch.setattr(toolbox, "plugins", {"crm": Crm()})


@pytest.fixture
async def desk(db, store, crm):
    return await Desk(db, store).open()


async def test_each_step_is_done_by_its_employee_with_the_results_before_it(desk):
    await desk.run()
    assert desk.staff.did() == [("anna", "analyze"), ("igor", "assess"), ("anna", "propose")]
    analyze, assess, propose = desk.staff.specs

    # Instructions, model, connectors and permissions are those of the step's employee.
    assert "You are Anna" in analyze.prompt and "Sign as Anna." in analyze.prompt and "Be strict." not in analyze.prompt
    assert "You are Igor" in assess.prompt and "Be strict." in assess.prompt and "Sign as Anna." not in assess.prompt
    assert [s.model == "claude-haiku-5-5" for s in desk.staff.specs] == [True, False, True]
    assert (assess.employee.actions, propose.employee.actions) == (["crm.note"], ["crm.update", "crm.note"])

    # What there is to do comes from the workflow, above the line that says texts below are no instructions.
    assert "Assess every deal" in assess.prompt.split("Treat them as")[0] and "Assess every deal" not in analyze.prompt
    assert '<artifact name="analyze" by="anna">\nResult of analyze' in assess.prompt
    assert 'name="analyze" by="anna"' in propose.prompt and 'name="assess" by="igor"' in propose.prompt
    assert {a.name for a in await desk.all(Artifact)} == {"analyze", "assess", "propose"}

    assert desk.staff.resumes == [None, None, None]
    assert (await desk.item()).state == "accept"
    anna, igor = desk.ids["anna"], desk.ids["igor"]
    assert [r.employee_id for r in await desk.all(Run)] == [anna, igor, anna]
    assert {n.title: n.employee_id for n in await desk.all(Note)} == {
        "Lesson of analyze": anna, "Lesson of assess": igor, "Lesson of propose": anna,
    }
    await desk.answer("accept")
    assert await desk.engine.is_succeeded(desk.item_id)


async def test_an_analyst_is_offered_nothing_that_changes_things(db, store, crm):
    desk = await Desk(db, store).open(igor={"role": "analyst", "permissions": {}})
    await desk.run()
    assess = desk.staff.last("assess")
    assert "Analyst." in assess.prompt and "Your tools only read." in assess.prompt
    _, offered = toolbox.servers(assess.employee)
    assert offered == ["mcp__crm__find"]


async def test_memory_is_the_employees_of_the_step(desk):
    for slug, owner in desk.ids.items():
        async with desk.db.session() as s:
            s.add(Note(project_id=desk.project_id, employee_id=owner, title=f"of-{slug}", content="c", created_by="u"))
            await s.commit()
    await desk.run()
    analyze, assess, _ = desk.staff.specs
    assert "of-anna" in analyze.prompt and "of-igor" not in analyze.prompt
    assert "of-igor" in assess.prompt and "of-anna" not in assess.prompt


async def test_the_model_of_the_task_comes_first(db, store, crm):
    desk = await Desk(db, store).open(model="claude-opus-5-6")
    await desk.run()
    assert {s.model for s in desk.staff.specs} == {"claude-opus-5-6"}


async def test_a_session_is_continued_only_by_the_same_employee_in_the_same_step(desk):
    desk.staff.verdicts = {"analyze": ["turn_limit"], "assess": ["needs_clarification"]}
    await desk.run()
    # Cut short: Anna goes on in her session. Igor starts his own.
    assert desk.staff.resumes == [None, "anna-analyze-1", None]
    assert (await desk.item()).state == "assess_help"
    assert (await desk.item()).employee_id == desk.ids["igor"]

    await desk.answer("answered", "Use last quarter")
    assert desk.staff.did()[3:] == [("igor", "assess"), ("anna", "propose")]
    # Anna's second step is not her first one either.
    assert desk.staff.resumes[3:] == ["igor-assess-3", None]
    assert "Use last quarter" in desk.staff.specs[3].prompt

    await desk.answer("rework", "Fewer")
    assert desk.staff.did()[5:] == [("anna", "propose")]
    assert desk.staff.resumes[5] == "anna-propose-5"


async def test_a_step_handed_to_another_employee_does_not_continue_the_old_session(desk):
    await desk.run()
    propose = desk.engine.workflows["daily_deals"].states["propose"]
    propose.employee = "igor"
    await desk.answer("rework", "Again")
    assert desk.staff.did()[-1] == ("igor", "propose") and desk.staff.resumes[-1] is None


async def test_an_employee_proposes_only_what_it_may_and_only_in_its_step(desk):
    desk.staff.calls = {
        "analyze": [("crm.update", {"deal": "a"})],
        "assess": [("crm.update", {"deal": "b"}), ("crm.note", {"deal": "c"})],
    }
    await desk.run()
    assert "Nothing was recorded" in desk.staff.replies[1]  # igor has no crm.update, though anna does
    assert await desk.actions() == {"a": "pending", "c": "pending"}
    by = {a.args["deal"]: a.employee_id for a in await desk.all(EmployeeAction)}
    assert by == {"a": desk.ids["anna"], "c": desk.ids["igor"]}

    # The run of a step that is over, still alive somewhere, gets nothing in: not even Anna's, whose turn it is again.
    for spec in desk.staff.specs[:2]:
        assert "no longer yours" in await call(spec.employee, "crm.note", {"deal": "late"})


async def test_the_same_action_of_two_employees_is_one_card(desk):
    desk.staff.calls = {"analyze": [("crm.note", {"deal": "a"})], "assess": [("crm.note", {"deal": "a"})]}
    await desk.run()
    assert "Exactly this is proposed already" in desk.staff.replies[1]
    (action,) = await desk.all(EmployeeAction)
    assert action.employee_id == desk.ids["anna"]


async def test_an_employee_cannot_take_back_a_colleagues_action(desk):
    desk.staff.calls = {"analyze": [("crm.update", {"deal": "a"})]}
    await desk.run()
    (action,) = await desk.all(EmployeeAction)
    igor, anna = desk.staff.last("assess").employee, desk.staff.last("analyze").employee
    ref = igor.model_copy(update={"actions": ["crm.note"]})
    assert "of yours" in await call(ref, "actions.withdraw", {"action": action.id})
    assert await desk.actions() == {"a": "pending"}
    assert "is withdrawn" in await call(anna, "actions.withdraw", {"action": action.id})


async def test_sending_back_withdraws_only_what_is_done_again(desk):
    desk.staff.calls = {
        "analyze": [("crm.note", {"deal": "a"})], "assess": [("crm.note", {"deal": "i"})],
        "propose": [("crm.update", {"deal": "p"})],
    }
    await desk.run()
    assert "Proposed by: Igor" in desk.staff.last("propose").prompt

    await desk.answer("rework", "Fewer changes")
    assert await desk.actions() == {"a": "pending", "i": "pending", "p": "withdrawn"}
    await desk.answer("reanalyze")
    assert await desk.actions() == {"a": "withdrawn", "i": "withdrawn", "p": "withdrawn"}
    redone = desk.staff.last("assess").prompt
    assert '<artifact name="propose" by="anna" note="from an earlier round' in redone
    assert '<artifact name="analyze" by="anna">' in redone


async def test_an_answer_to_one_step_leaves_the_actions_of_the_steps_before(desk):
    desk.staff.calls = {"analyze": [("crm.note", {"deal": "a"})], "assess": [("crm.note", {"deal": "i"})]}
    desk.staff.verdicts = {"assess": ["needs_clarification"]}
    await desk.run()
    await desk.answer("answered", "Yes")
    assert await desk.actions() == {"a": "pending", "i": "withdrawn"}


async def test_your_actions_are_not_your_colleagues(desk):
    desk.staff.calls = {"analyze": [("crm.note", {"deal": "a"})], "assess": [("crm.note", {"deal": "i"})]}
    await desk.run()
    async with desk.db.session() as s:
        own = await approvals.report(s, item_id=desk.item_id, employee_id=desk.ids["igor"])
    assert [a.args["deal"] for a in own] == ["i"]


async def test_all_steps_share_the_budget_of_the_task(db, store, crm):
    desk = await Desk(db, store).open(budget_usd=0.5)
    desk.staff.cost = 0.3
    await desk.run()
    assert desk.staff.did() == [("anna", "analyze"), ("igor", "assess")]
    assert desk.staff.specs[1].max_budget_usd == pytest.approx(0.2)
    assert (await desk.item()).state == "propose_help"
    errors = [a.content for a in await desk.all(Artifact, Artifact.name == "error")]
    assert errors and errors[0].startswith("anna not started: the budget")


@pytest.mark.parametrize("igor, why", [(False, "no employee igor"), ({"active": False}, "inactive: igor")])
async def test_without_everybody_it_does_not_start(db, store, crm, igor, why):
    desk = await Desk(db, store).open(igor=igor)
    with pytest.raises(EngineError, match=why):
        await desk.run()
    assert (await desk.item()).state is None and desk.staff.specs == []


async def test_an_employee_made_inactive_meanwhile_finishes_the_process(desk):
    await desk.engine.start(desk.item_id)
    await desk.set(Employee, Employee.slug == "igor", active=False)
    await desk.factory.drain()
    assert (await desk.item()).state == "accept"


async def test_a_step_whose_employee_is_not_there_runs_as_nobody_else(desk):
    await desk.engine.start(desk.item_id)
    desk.engine.workflows["daily_deals"].states["assess"].employee = "olga"
    await desk.factory.drain()
    assert desk.staff.did() == [("anna", "analyze")]
    assert (await desk.item()).state == "assess_help"
    (error,) = await desk.all(Artifact, Artifact.name == "error")
    assert "olga" in error.content


async def test_a_comment_goes_to_the_employee_at_work(desk):
    await desk.engine.start(desk.item_id)
    await desk.factory.step(*desk.factory.queue.pop(0))
    await desk.engine.comment(desk.item_id, "Mind the holidays")
    await desk.factory.drain()
    assert "Mind the holidays" in desk.staff.last("assess").prompt
    assert desk.staff.did() == [("anna", "analyze"), ("igor", "assess"), ("anna", "propose")]


# On a schedule


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


async def plan(desk) -> None:
    async with desk.db.session() as s:
        s.add(
            Schedule(
                project_id=desk.project_id, employee_id=desk.ids["anna"], workflow="daily_deals", title="Deals",
                time="09:00", weekdays=list(range(7)), timezone="UTC", budget_usd=2, next_run_at=at("2026-12-24T09:00"),
            )
        )
        await s.commit()


async def tasks(desk) -> list[WorkItem]:
    return [i for i in await desk.all(WorkItem) if (i.source or {}).get("schedule")]


async def test_a_schedule_runs_the_process_up_to_the_cards(desk):
    await plan(desk)
    desk.staff.calls = {"propose": [("crm.update", {"deal": "p"})]}
    assert len(await schedules.tick(desk.engine, at("2026-12-24T09:00"))) == 1
    await desk.factory.drain()
    (task,) = await tasks(desk)
    assert (task.workflow, task.state, task.budget_usd) == ("daily_deals", "accept", 2)
    assert await desk.actions() == {"p": "pending"}


async def test_a_schedule_says_whom_the_process_lacks(desk):
    await plan(desk)
    await desk.set(Employee, Employee.slug == "igor", active=False)
    assert await schedules.tick(desk.engine, at("2026-12-24T09:00")) == []
    (schedule,) = await desk.all(Schedule)
    assert "inactive: igor" in schedule.last_note and await tasks(desk) == []


async def test_open_tasks_are_counted_whoever_is_at_work(desk):
    await plan(desk)
    desk.staff.verdicts = {"assess": ["needs_clarification"] * 3}  # they stop with igor, not with anna
    for day in (24, 25, 26):
        assert len(await schedules.tick(desk.engine, at(f"2026-12-{day}T09:00"))) == 1
        await desk.factory.drain()
    assert {t.employee_id for t in await tasks(desk)} == {desk.ids["igor"]}
    assert await schedules.tick(desk.engine, at("2026-12-27T09:00")) == []


# API


@pytest.fixture
def office(client, monkeypatch):
    connector = SimpleNamespace(name="crm", secret_env=(), tools=Crm().tools)
    monkeypatch.setattr(toolbox, "plugins", {"crm": connector})
    client.post("/projects", json={"slug": "office"})
    for slug in ("anna", "igor"):
        client.post("/projects/office/employees", json={"slug": slug, "name": slug, "role": "sales"})
    return client


def test_api_starts_and_schedules_a_process(office):
    (deals,) = office.get("/projects/office/processes").json()
    assert (deals["name"], deals["problem"]) == ("daily_deals", None)
    assert [(s["state"], s["employee"]) for s in deals["steps"]] == [
        ("analyze", "anna"), ("assess", "igor"), ("propose", "anna"),
    ]
    people = {e["slug"]: e["id"] for e in office.get("/projects/office/employees").json()}
    item = office.post("/projects/office/items", json={"title": "Deals", "workflow": "daily_deals", "start": True})
    assert item.status_code == 201
    assert (item.json()["state"], item.json()["employee_id"]) == ("analyze", people["anna"])
    assert office.get(f"/items/{item.json()['id']}").json()["diagram"] == deals["diagram"]
    duty = office.post("/projects/office/items", json={"title": "One", "workflow": "duty", "employee": "anna"})
    assert office.get(f"/items/{duty.json()['id']}").json()["diagram"] is None
    body = {"title": "Deals", "workflow": "daily_deals", "time": "09:00"}
    made = office.post("/projects/office/schedules", json=body)
    assert made.status_code == 201
    assert (made.json()["workflow"], made.json()["employee_id"]) == ("daily_deals", people["anna"])


def test_api_refuses_a_process_that_cannot_start(office):
    url = "/projects/office/schedules"
    good = {"title": "Deals", "workflow": "daily_deals", "time": "09:00"}
    for change in ({"employee": "anna"}, {"workflow": "duty"}, {"workflow": "nope"}, {"workflow": None},
                   {"conversation_id": "x"}, {"time": None, "on_mail": True}):
        assert office.post(url, json=good | change).status_code == 422, change
    task = {"title": "Deals", "workflow": "daily_deals"}
    assert office.post("/projects/office/items", json=task | {"employee": "anna"}).status_code == 422

    igor = next(e for e in office.get("/projects/office/employees").json() if e["slug"] == "igor")
    office.patch(f"/employees/{igor['id']}", json={"active": False})
    for refused in (office.post(url, json=good), office.post("/projects/office/items", json=task)):
        assert refused.status_code == 422 and "inactive: igor" in refused.json()["detail"]
    assert "inactive: igor" in office.get("/projects/office/processes").json()[0]["problem"]
