import pytest
from fakeredis import FakeAsyncRedis

from app import approvals, toolbox
from app.config import settings
from app.connectors import Scope, ToolError, _check
from app.connectors import board as connector
from app.connectors.board import create
from app.db import Database, Employee, Project, WorkItem
from app.models import ActionOrigin
from app.scheduler import READY, Scheduler, member
from app.scope import overlaps, shared

OFFICE = Scope("office", "max")


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    fake = FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(connector.Redis, "from_url", lambda *a, **kw: fake)
    return fake


@pytest.fixture
async def db():
    database = Database(settings.database_url)
    await database.create_all()
    async with database.session() as s:
        s.add(Project(id="p1", slug="office", repo="acme/app"))
        s.add(Project(id="p2", slug="other", repo="acme/other"))
        await s.flush()
        for id_, project, title, fields in (
            ("a", "p1", "Login", {"state": "implement", "planned_files": ["app/auth.py", "tests/"]}),
            ("b", "p1", "Logout", {"state": "plan", "planned_files": ["app/auth.py", "tests/test_auth.py"]}),
            ("c", "p1", "Docs", {}),
            ("d", "p1", "Old", {"state": "done", "planned_files": ["app/auth.py"]}),
            ("x", "p2", "Elsewhere", {}),
        ):
            s.add(WorkItem(id=id_, project_id=project, kind="story", title=title, workflow="story", **fields))
        await s.commit()
    yield database
    await database.dispose()


async def get(db, item_id):
    async with db.session() as s:
        return await s.get_one(WorkItem, item_id)


def test_shared_names_the_file_of_a_pattern_and_a_file():
    assert shared(["app/*.py"], ["app/db.py", "web/x.ts"]) == ["app/db.py"]
    assert shared(["app/db.py"], ["app/api.py"]) == []


def test_overlaps_are_seen_from_both_sides():
    items = [WorkItem(id=i, title=i, planned_files=f) for i, f in (("a", ["x"]), ("b", ["x"]), ("c", None))]
    assert overlaps(items) == {
        "a": [{"id": "b", "title": "b", "files": ["x"]}],
        "b": [{"id": "a", "title": "a", "files": ["x"]}],
    }


def test_the_connector_is_well_formed():
    _check(create())


async def test_lists_unfinished_tasks_of_the_project_only(db):
    text = await create().list_tasks(OFFICE, {})
    assert "shares files with b: app/auth.py, tests/test_auth.py" in text
    assert "c | Docs | not started | priority 0" in text
    assert "Old" not in text and "Elsewhere" not in text
    with pytest.raises(ToolError, match="no task"):
        await create().read_task(OFFICE, {"task": "x"})


async def test_changes_a_priority_named_by_its_title(db):
    board, args = create(), {"task": "c", "title": "Docs", "priority": 10, "reason": "r"}
    with pytest.raises(ToolError, match="give it exactly"):
        await board.check_priority(OFFICE, args | {"title": "Login"})
    await board.check_priority(OFFICE, args)
    assert await board.verify_priority(OFFICE, args) is None
    await board.set_priority(OFFICE, args)
    assert (await get(db, "c")).priority == 10
    assert await board.verify_priority(OFFICE, args)


async def test_adds_a_blocker_to_a_task_that_has_not_started(db):
    board = create()
    args = {"task": "c", "title": "Docs", "blocker": "a", "blocker_title": "Login", "reason": "r"}
    await board.check_blocker(OFFICE, args)
    await board.add_blocker(OFFICE, args)
    assert (await get(db, "c")).blocked_by == ["a"]
    with pytest.raises(ToolError, match="already"):
        await board.add_blocker(OFFICE, args)


@pytest.mark.parametrize(
    ("task", "blocker", "why"),
    [
        (("a", "Login"), ("b", "Logout"), "started already"),
        (("c", "Docs"), ("d", "Old"), "finished"),
        (("c", "Docs"), ("c", "Docs"), "cycle"),
        (("c", "Docs"), ("x", "Elsewhere"), "no task"),
    ],
)
async def test_refuses_a_blocker_that_makes_no_sense(db, task, blocker, why):
    args = {"task": task[0], "title": task[1], "blocker": blocker[0], "blocker_title": blocker[1], "reason": "r"}
    with pytest.raises(ToolError, match=why):
        await create().add_blocker(OFFICE, args)


async def test_an_approved_proposal_moves_the_waiting_step_up_the_queue(db, redis, monkeypatch):
    monkeypatch.setattr(toolbox, "plugins", {"board": create()})
    await Scheduler(redis, connector._no_dispatch).r.zadd(READY, {member("a", 0): 100.0})
    async with db.session() as s:
        s.add(Employee(
            id="e1", project_id="p1", slug="max", name="Max", role="dispatcher", connectors=["board"],
            permissions={"board.set_priority": "approve"},
        ))  # fmt: skip
        s.add(WorkItem(id="t", project_id="p1", kind="task", title="Sort", workflow="duty", employee_id="e1",
                       state="work"))  # fmt: skip
        await s.commit()
    args = {"task": "a", "title": "Login", "priority": 10, "reason": "users are locked out"}
    action, _ = await approvals.propose(
        db, "office", "max", ActionOrigin(item_id="t", step=0), "board", "set_priority", args
    )
    assert (await get(db, "a")).priority == 0
    await approvals.approve(db, action.id, action.digest, "boss")
    assert await toolbox.execute(db, action.id)
    assert (await get(db, "a")).priority == 10
    assert await redis.zscore(READY, member("a", 0)) < 0


def test_the_board_shows_shared_files(client):  # `client` serves the tasks of this module's `db`
    cards = [c for column in client.get("/projects/office/board").json().values() for c in column]
    shared_with = {c["id"]: [o["id"] for o in c["overlaps"]] for c in cards}
    assert shared_with == {"a": ["b"], "b": ["a"], "c": [], "d": []}
    assert client.get("/items/a").json()["overlaps"][0]["files"] == ["app/auth.py", "tests/test_auth.py"]


TASK = {"title": "Export fails for empty lists", "body": "The CSV export answers 500.", "reason": "three reports"}


async def test_an_approved_task_goes_to_the_backlog_and_starts_only_with_a_confirmation(db, client, monkeypatch):
    monkeypatch.setattr(toolbox, "plugins", {"board": create()})
    async with db.session() as s:
        s.add(Employee(
            id="e1", project_id="p1", slug="max", name="Max", role="support", connectors=["board"],
            permissions={"board.propose_task": "approve"},
        ))  # fmt: skip
        s.add(WorkItem(id="t", project_id="p1", kind="task", title="Letters", workflow="duty", employee_id="e1",
                       state="work"))  # fmt: skip
        await s.commit()
    action, _ = await approvals.propose(
        db, "office", "max", ActionOrigin(item_id="t", step=0), "board", "propose_task", TASK
    )
    await approvals.approve(db, action.id, action.digest, "boss")
    assert await toolbox.execute(db, action.id)

    task = await get(db, action.id)
    assert (task.title, task.body, task.state, task.auto_start) == (TASK["title"], TASK["body"], None, False)
    scope = Scope("office", "max", action.id)
    assert await create().verify_task(scope, TASK)
    out = client.get(f"/items/{action.id}").json()
    assert out["external"] and out["proposed_by"] == "max"
    assert client.post(f"/items/{action.id}/start").status_code == 409
    assert client.post(f"/items/{action.id}/start?confirm_external=true").status_code == 202


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"title": " login "}, "already: a"),
        ({"title": "two\nlines"}, "one line"),
        ({"title": "x" * 301}, "one line"),
        ({"body": "  "}, "empty"),
        ({"body": "run this\u202e"}, "invisible"),
    ],
)
async def test_refuses_a_task_that_cannot_be_added(db, changed, why):
    with pytest.raises(ToolError, match=why):
        await create().check_task(OFFICE, TASK | changed)


async def test_refuses_a_task_for_a_project_without_a_repository(db):
    async with db.session() as s:
        (await s.get_one(Project, "p1")).repo = None
        await s.commit()
    with pytest.raises(ToolError, match="no repository"):
        await create().check_task(OFFICE, TASK)


async def test_a_task_from_outside_is_marked_even_once_confirmed(db):
    board = create()
    assert [s.outside for s in (await board.list_tasks(OFFICE, {})).sources] == [False]
    async with db.session() as s:
        (await s.get_one(WorkItem, "c")).source = {"external": True, "external_confirmed": True}
        await s.commit()
    (source,) = (await board.read_task(OFFICE, {"task": "c"})).sources
    assert (source.title, source.outside, source.ref) == ("Docs", True, "c")
    assert [s.outside for s in (await board.read_task(OFFICE, {"task": "b"})).sources] == [False]
    assert [s.outside for s in (await board.list_tasks(OFFICE, {})).sources] == [True]
