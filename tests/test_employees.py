import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app import toolbox
from app.codex import unsupported
from app.connectors import Scope, Tool, ToolError, load
from app.connectors.knowledge import Knowledge, KnowledgeSettings
from app.db import Employee, HumanRequest, Note, Project, WorkItem
from app.engine import EngineError
from app.execution import item_workspace
from app.memory import render
from app.models import ActionOrigin, EmployeeRef, TaskCreate
from app.runner import AgentOutcome, build_options
from app.workflow import Workflow
from tests.test_engine import Factory

SCHEMA = {"type": "object", "properties": {}}


def connector(name="crm", run=None, effect="read", tool="find"):
    async def nothing(scope, args):
        return ""

    return SimpleNamespace(name=name, secret_env=(), tools=[Tool(tool, "Find.", SCHEMA, run or nothing, effect)])


@pytest.fixture
def knowledge(tmp_path, monkeypatch):
    root = tmp_path / "knowledge"
    (root / "office" / "faq").mkdir(parents=True)
    (root / "office" / "prices.md").write_text("# Prices\nThe Basic plan costs 10 euros.\n")
    (root / "office" / "faq" / "refunds.txt").write_text("Refunds within 14 days.\n")
    (root / "office" / "keys.env").write_text("TOKEN=1")
    (root / "other").mkdir()
    (root / "other" / "secret.md").write_text("The other project's prices.")
    (root / "office" / "link.md").symlink_to(root / "other" / "secret.md")
    plugin = Knowledge(KnowledgeSettings(dir=root))
    monkeypatch.setattr(toolbox, "plugins", {"knowledge": plugin})
    return plugin


OFFICE = Scope(project="office", employee="anna")


# Connectors


@pytest.mark.parametrize("bad, why", [({"effect": "maybe"}, "read or write"), ({"name": "actions"}, "is taken")])
def test_connector_must_say_what_it_does_and_leave_the_harness_its_name(monkeypatch, bad, why):
    monkeypatch.setitem(sys.modules, "acme.crm", SimpleNamespace(create=lambda: connector(**bad)))
    with pytest.raises(ValueError, match=why):
        load(["acme.crm"])


@pytest.mark.parametrize("bad", [{"name": "my__crm"}, {"tool": "Find-It"}, {"name": ""}])
def test_connector_names_must_make_tool_names(monkeypatch, bad):
    monkeypatch.setitem(sys.modules, "acme.crm", SimpleNamespace(create=lambda: connector(**bad)))
    with pytest.raises(ValueError, match="bad connector or tool name"):
        load(["acme.crm"])


async def test_knowledge_finds_and_reads_only_the_projects_documents(knowledge):
    assert (await knowledge.search(OFFICE, {"query": "basic price"})).startswith("prices.md: ")
    assert await knowledge.search(OFFICE, {"query": ""}) == "faq/refunds.txt\nprices.md"
    assert "14 days" in await knowledge.read(OFFICE, {"path": "faq/refunds.txt"})
    outside = ("../other/secret.md", "link.md", "keys.env", str(knowledge.root / "other/secret.md"))
    for path in outside:
        with pytest.raises(ToolError, match="no document"):
            await knowledge.read(OFFICE, {"path": path})
    assert "no documents" in await knowledge.search(Scope("empty", "anna"), {"query": "price"})


async def test_knowledge_reads_long_documents_in_parts(knowledge):
    (knowledge.root / "office" / "long.md").write_text("a" * 12_000 + "tail")
    assert "offset=12000" in await knowledge.read(OFFICE, {"path": "long.md"})
    assert await knowledge.read(OFFICE, {"path": "long.md", "offset": 12_000}) == "tail"


async def test_tool_errors_reach_the_agent_without_secrets():
    async def told(scope, args):
        raise ToolError("no such deal")

    async def crashed(scope, args):
        raise RuntimeError("https://crm/?token=s3cret")

    results = [
        await toolbox._wrap("crm", connector(run=run).tools[0], OFFICE).handler({}) for run in (told, crashed)
    ]
    assert all(r["is_error"] for r in results)
    assert results[0]["content"][0]["text"] == "no such deal"
    assert results[1]["content"][0]["text"] == "find failed: RuntimeError"


# The agent's options


def test_employee_gets_its_connectors_tools_and_nothing_else(tmp_path, knowledge):
    spec = TaskCreate(prompt="p", employee=EmployeeRef(project="office", slug="anna", connectors=["knowledge"]))
    options = build_options(spec, tmp_path, None)
    assert options.tools == []
    assert options.allowed_tools == ["mcp__knowledge__search", "mcp__knowledge__read"]
    assert list(options.mcp_servers) == ["knowledge"]
    assert options.strict_mcp_config and options.setting_sources == [] and options.permission_mode == "dontAsk"
    assert "git repository" not in options.system_prompt


def test_employee_with_a_connector_this_worker_lacks_does_not_run(tmp_path, knowledge):
    spec = TaskCreate(prompt="p", employee=EmployeeRef(project="office", slug="anna", connectors=["crm"]))
    with pytest.raises(RuntimeError, match="crm"):
        build_options(spec, tmp_path, None)


def test_employee_has_no_repo_and_no_codex():
    ref = EmployeeRef(project="office", slug="anna")
    assert "Claude Code only" in (unsupported(TaskCreate(prompt="p", employee=ref)) or "")
    for extra in ({"repo_url": "https://x"}, {"verify_command": "make"}, {"allowed_tools": ["Bash"]}):
        with pytest.raises(ValidationError):
            TaskCreate(prompt="p", employee=ref, **extra)


def test_employee_workflow_cannot_need_a_repo():
    ends = {"failed": {"terminal": "failed"}, "cancelled": {"terminal": "cancelled"}}
    for state in ({"action": "open_pr"}, {"check": "ci"}, {"agent": "x", "verify": True}, {"agent": "x", "diff": True}):
        with pytest.raises(ValidationError, match="employee workflow"):
            Workflow.model_validate({"name": "w", "employee": True, "initial": "a", "states": {"a": state} | ends})


# A task from start to finish


class Clerk:
    """Asks first, then answers; keeps what it was run with."""

    def __init__(self):
        self.specs: list[TaskCreate] = []
        self.resumes: list[str | None] = []

    async def __call__(self, spec, *, cwd, resume, emit):
        assert cwd.is_dir() and not (cwd / ".git").exists()
        self.specs.append(spec)
        self.resumes.append(resume)
        await emit("session", {"session_id": "s1"})
        first = len(self.specs) == 1
        if first:
            out = {"verdict": "needs_clarification", "summary": "Which plan?"}
        else:
            notes = [{"title": "Customers mean Basic", "content": "Ask only once."}]
            out = {"verdict": "done", "summary": "Dear customer", "notes": notes}
        return AgentOutcome("s1", "", False, cost_usd=0.1, num_turns=1, structured_output=out)


async def hire(db, **fields) -> tuple[str, str]:
    """(employee id, item id) of a project without a repository."""
    async with db.session() as s:
        project = Project(slug="office", repo=None)
        s.add(project)
        await s.flush()
        employee = Employee(
            project_id=project.id, slug="anna", name="Anna", role="support", instructions="Sign as Anna.",
            **{"connectors": ["knowledge"], "model": "claude-haiku-5-5", **fields},
        )
        s.add(employee)
        await s.flush()
        item = WorkItem(
            project_id=project.id, kind="task", title="Reply", body="How much is it?", workflow="duty",
            employee_id=employee.id,
        )
        s.add(item)
        await s.commit()
        return employee.id, item.id


async def test_task_goes_through_a_question_to_an_accepted_result(db, store, knowledge):
    clerk = Clerk()
    factory = Factory(db, store, gh=None, runner=clerk)
    employee_id, item_id = await hire(db)

    await factory.engine.start(item_id)
    await factory.drain()
    spec = clerk.specs[0]
    origin = ActionOrigin(item_id=item_id, step=1)
    assert spec.employee == EmployeeRef(project="office", slug="anna", connectors=["knowledge"], origin=origin)
    assert spec.model == "claude-haiku-5-5" and spec.verify_command is None
    for text in ("You are Anna", "Customer support.", "Sign as Anna.", "How much is it?"):
        assert text in spec.prompt
    assert "$" not in spec.prompt.replace("$5.00", "")

    request = await factory.open_request(item_id)
    assert request.state == "clarify"
    await factory.engine.answer(request.id, "answered", "The Basic plan")
    await factory.drain()
    assert clerk.resumes == [None, "s1"]
    assert "The Basic plan" in clerk.specs[1].prompt

    request = await factory.open_request(item_id)
    assert request.state == "accept"
    await factory.engine.answer(request.id, "accept")
    assert await factory.engine.is_succeeded(item_id)
    assert not item_workspace(item_id).exists()

    async with db.session() as s:
        note = await s.scalar(select(Note))
        assert (note.employee_id, note.status) == (employee_id, "proposed")


async def test_task_does_not_need_access_to_github(db, store, knowledge):
    def no_github(project):
        raise RuntimeError("HARNESS_GITHUB_TOKEN is not set")

    from app.steps import run_step

    clerk = Clerk()
    factory = Factory(db, store, gh=None, runner=clerk)
    _, item_id = await hire(db)
    await factory.engine.start(item_id)
    await run_step(
        *factory.queue.pop(), engine=factory.engine, store=store, worker_id="w", runner=clerk, github_factory=no_github
    )
    assert (await factory.item(item_id)).state == "clarify"


async def test_inactive_employee_gets_no_new_tasks(db, store):
    factory = Factory(db, store, gh=None, runner=Clerk())
    _, item_id = await hire(db, active=False)
    with pytest.raises(EngineError, match="inactive"):
        await factory.engine.start(item_id)


async def test_an_employees_notes_are_its_own(db):
    employee_id, _ = await hire(db)
    async with db.session() as s:
        project_id = (await s.get(Employee, employee_id)).project_id
        for title, owner in (("shared", None), ("hers", employee_id)):
            note = Note(project_id=project_id, employee_id=owner, title=title, content="c", created_by="user")
            s.add(note)
        await s.commit()
        assert "hers" not in await render(s, project_id)
        both = await render(s, project_id, employee_id)
        assert "hers" in both and "shared" in both


# API


def test_api_hires_an_employee_and_gives_it_a_task(client, knowledge):
    assert client.post("/projects", json={"slug": "office"}).json()["repo"] is None
    options = client.get("/employees/options").json()
    assert {"analyst", "sales", "support"} <= set(options["roles"])
    assert options["connectors"][0]["name"] == "knowledge"

    anna = {"slug": "anna", "name": "Anna", "role": "support", "connectors": ["knowledge"]}
    made = client.post("/projects/office/employees", json=anna)
    assert made.status_code == 201
    assert client.post("/projects/office/employees", json=anna).status_code == 409
    assert [e["slug"] for e in client.get("/projects/office/employees").json()] == ["anna"]

    item = client.post("/projects/office/items", json={"title": "Reply", "employee": "anna", "start": True})
    assert item.status_code == 201
    assert (item.json()["workflow"], item.json()["state"]) == ("duty", "work")
    assert item.json()["employee_id"] == made.json()["id"]

    url = f"/employees/{made.json()['id']}"
    assert client.patch(url, json={"active": False}).json()["active"] is False
    refused = client.post("/projects/office/items", json={"title": "More", "employee": "anna", "start": True})
    assert refused.status_code == 422 and "inactive" in refused.json()["detail"]
    assert client.patch(url, json={"role": None}).status_code == 422


@pytest.mark.parametrize(
    "change", [{"role": "../planner"}, {"connectors": ["crm"]}, {"model": "codex/gpt-5.5"}, {"slug": "../x"}]
)
def test_api_refuses_employees_that_could_not_work(client, knowledge, change):
    client.post("/projects", json={"slug": "office"})
    body = {"slug": "anna", "name": "Anna", "role": "support"} | change
    assert client.post("/projects/office/employees", json=body).status_code == 422


def test_api_refuses_tasks_nobody_could_do(client, knowledge):
    client.post("/projects", json={"slug": "office"})
    client.post("/projects", json={"slug": "app", "repo": "acme/app"})
    client.post("/projects/office/employees", json={"slug": "anna", "name": "Anna", "role": "support"})
    for project, body in (
        ("office", {}),  # a story without a repository
        ("office", {"workflow": "duty"}),  # nobody to do it
        ("office", {"employee": "anna", "workflow": "story"}),
        ("app", {"employee": "anna"}),  # works in another project
    ):
        r = client.post(f"/projects/{project}/items", json={"title": "t", **body})
        assert r.status_code == 422, (project, body)
        plan = {"items": [{"key": "a", "title": "t", **body}]}
        assert client.post(f"/projects/{project}/plan", json=plan).status_code == 422
    assert client.post("/projects/office/import-issues").status_code == 422


async def test_a_resumed_session_is_told_of_changed_settings(db, store, knowledge):
    clerk = Clerk()
    factory = Factory(db, store, gh=None, runner=clerk)
    employee_id, item_id = await hire(db)

    async def answer(option, comment):
        async with db.session() as s:
            request = await s.scalar(select(HumanRequest).where(HumanRequest.answer.is_(None)))
        await factory.engine.answer(request.id, option, comment)
        await factory.drain()
        return clerk.specs[-1]

    await factory.engine.start(item_id)
    await factory.drain()
    spec = await answer("answered", "The Basic one.")
    assert spec.resume_session == "s1" and "<current_instructions>" not in spec.prompt  # nothing changed

    async with db.session() as s:
        (await s.get_one(Employee, employee_id)).instructions = "Sign as Ann."
        await s.commit()
    spec = await answer("rework", "Sign it anew.")
    assert spec.resume_session == "s1" and "Sign as Ann." in spec.prompt.split("</current_instructions>")[0]
    assert "Sign as Ann." not in (await answer("rework", "Shorter.")).prompt  # told once
