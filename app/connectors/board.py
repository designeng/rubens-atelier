"""Board connector: the project's coding tasks, for employees that order them or ask for new ones.

It reads the unfinished tasks and proposes a priority, a blocker or a new task; a person approves each
(see app/approvals.py). Tasks of other employees are not shown: they have no code to conflict over.

A proposed task only goes to the backlog. Its text may repeat what an outsider wrote (a customer's
letter), and the agent that does it can run commands, so it is marked `external`, as a story from an
outsider's issue is: starting it takes a confirmation of its own, and `auto_start` doesn't start it.

The harness's own database is what it reads and writes, so it has no settings or credentials.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import approvals
from .. import scope as plans
from ..config import settings
from ..db import Artifact, Database, Project, WorkItem
from ..scheduler import Scheduler
from ..workflow import load_workflows
from . import Connector, Effect, Reading, Scope, Source, Tool, ToolError

MAX_BODY = 8_000
MAX_PLAN = 8_000
MAX_FILES = 15  # per task in the list
MAX_TITLE = 300  # the column's
# The same values the board offers: Low, Normal, High, Urgent are -10, 0, 10, 50.
PRIORITY = {"type": "integer", "minimum": -100, "maximum": 100}
TASK = {"type": "string", "description": "The task's id, as list_tasks shows it"}
TITLE = {"type": "string", "description": "The task's title, exactly as list_tasks shows it"}
REASON = {"type": "string", "description": "Why, in a sentence or two: the person decides by it"}


class Board(Connector):
    name = "board"
    secret_env = ()

    def __init__(self) -> None:
        self.workflows = load_workflows(settings.workflows_dir)
        self.tools = (
            Tool(
                name="list_tasks",
                description=(
                    "The project's unfinished tasks, highest priority first: state, priority, blockers, the files "
                    "a plan names and the tasks that share them. A task not started yet has no plan."
                ),
                input_schema=_object({}),
                run=self.list_tasks,
                effect="read",
            ),
            Tool(
                name="read_task",
                description="One task's description and, if it has been planned, its plan.",
                input_schema=_object({"task": TASK}),
                run=self.read_task,
                effect="read",
            ),
            Tool(
                name="set_priority",
                description=(
                    "Change a task's priority: higher runs first. Low -10, Normal 0, High 10, Urgent 50."
                ),
                input_schema=_object({"task": TASK, "title": TITLE, "priority": PRIORITY, "reason": REASON}),
                run=self.set_priority,
                check=self.check_priority,
                verify=self.verify_priority,
                effect="write",
            ),
            Tool(
                name="add_blocker",
                description=(
                    "Make a task that hasn't started wait until another one is merged. For a real dependency, "
                    "or two tasks that would change the same code."
                ),
                input_schema=_object(
                    {"task": TASK, "title": TITLE, "blocker": TASK, "blocker_title": TITLE, "reason": REASON}
                ),
                run=self.add_blocker,
                check=self.check_blocker,
                verify=self.verify_blocker,
                effect="write",
            ),
            Tool(
                name="propose_task",
                description=(
                    "Ask for a new coding task, when a colleague asked you for one: a defect or a missing feature. "
                    "Look at list_tasks first and don't repeat a task. In the body say what is wrong or missing, "
                    "for whom, and how to tell that it is done; not how to change the code. No names, addresses "
                    "or other personal data: the text may end up in a public pull request. It goes to the "
                    "backlog; a person decides whether and when it is started."
                ),
                input_schema=_object(
                    {
                        "title": {"type": "string", "description": "What is to be done, in one line"},
                        "body": {"type": "string", "description": "The task in full: the coding agent sees no more"},
                        "reason": REASON,
                    }
                ),
                run=self.propose_task,
                check=self.check_task,
                verify=self.verify_task,
                effect="write",
            ),
        )

    # Reading

    async def list_tasks(self, scope: Scope, args: dict[str, Any]) -> str:
        async with _session() as s:
            tasks = await self._unfinished(s, scope)
        if not tasks:
            return Reading("There are no unfinished tasks.")
        titles = {t.id: t.title for t in tasks}
        overlaps = plans.overlaps([t for t in tasks if t.planned_files])
        lines = []
        for t in sorted(tasks, key=lambda t: (-t.priority, t.created_at)):
            lines.append(f"{t.id} | {t.title} | {t.state or 'not started'} | priority {t.priority}")
            if waits := [f"{b} ({titles.get(b, 'finished')})" for b in t.blocked_by or []]:
                lines.append(f"  blocked by: {', '.join(waits)}")
            if files := t.planned_files:
                more = f", and {len(files) - MAX_FILES} more" if len(files) > MAX_FILES else ""
                lines.append(f"  files: {', '.join(files[:MAX_FILES])}{more}")
            for other in overlaps.get(t.id, []):
                lines.append(f"  shares files with {other['id']}: {', '.join(other['files'][:MAX_FILES])}")
        return Reading("\n".join(lines), Source("unfinished tasks", outside=any(map(_outsiders, tasks))))

    async def read_task(self, scope: Scope, args: dict[str, Any]) -> str:
        async with _session() as s:
            task = await self._task(s, scope, args["task"])
            plan = await s.scalar(
                select(Artifact.content)
                .where(Artifact.item_id == task.id, Artifact.name == "planner")
                .order_by(Artifact.created_at.desc())
                .limit(1)
            )
        text = f"{task.title}\n\n{task.body[:MAX_BODY] or '(no description)'}"
        source = Source(task.title, outside=_outsiders(task), ref=task.id)
        return Reading(f"{text}\n\n--- Plan ---\n{plan[:MAX_PLAN]}" if plan else text, source)

    # Priority

    async def check_priority(self, scope: Scope, args: dict[str, Any]) -> None:
        async with _session() as s:
            task = await self._named(s, scope, args["task"], args["title"])
        if task.priority == args["priority"]:
            raise ToolError(f"its priority is {task.priority} already")

    async def set_priority(self, scope: Scope, args: dict[str, Any]) -> Effect:
        async with _session() as s:
            task = await self._named(s, scope, args["task"], args["title"], lock=True)
            old, task.priority = task.priority, args["priority"]
            await s.commit()
        if old != task.priority:  # a step that waits for a slot moves in the queue
            redis = Redis.from_url(settings.redis_url, decode_responses=True)
            try:
                await Scheduler(redis, _no_dispatch).reprioritize(task.id, task.version, old, task.priority)
            finally:
                await redis.aclose()
        return Effect(f"priority of {task.title!r}: {old} → {task.priority}", ref=task.id)

    async def verify_priority(self, scope: Scope, args: dict[str, Any]) -> Effect | None:
        async with _session() as s:
            task = await self._task(s, scope, args["task"])
        if task.priority != args["priority"]:
            return None
        return Effect(f"the priority is {task.priority}", ref=task.id, exact=False)

    # Blockers

    async def check_blocker(self, scope: Scope, args: dict[str, Any]) -> None:
        async with _session() as s:
            await self._link(s, scope, args)

    async def add_blocker(self, scope: Scope, args: dict[str, Any]) -> Effect:
        async with _session() as s:
            task, blocker = await self._link(s, scope, args, lock=True)
            task.blocked_by = [*(task.blocked_by or []), blocker.id]
            await s.commit()
        return Effect(f"{task.title!r} now waits for {blocker.title!r}", ref=task.id)

    async def verify_blocker(self, scope: Scope, args: dict[str, Any]) -> Effect | None:
        async with _session() as s:
            task = await self._task(s, scope, args["task"])
        if args["blocker"] not in (task.blocked_by or []):
            return None
        return Effect("the task waits for the blocker", ref=task.id, exact=False)

    async def _link(self, s: AsyncSession, scope: Scope, args: dict[str, Any], lock: bool = False):
        task = await self._named(s, scope, args["task"], args["title"], lock=lock)
        blocker = await self._named(s, scope, args["blocker"], args["blocker_title"])
        if task.state is not None:
            raise ToolError("the task has started already: a blocker would no longer hold it back")
        if blocker.id in (task.blocked_by or []):
            raise ToolError("it waits for that task already")
        rows = await s.execute(select(WorkItem.id, WorkItem.blocked_by).where(WorkItem.project_id == task.project_id))
        graph = {r.id: r.blocked_by or [] for r in rows}
        seen, todo = set(), [blocker.id]
        while todo:
            current = todo.pop()
            if current == task.id:
                raise ToolError("blockers would form a cycle")
            if current not in seen:
                seen.add(current)
                todo.extend(graph.get(current, []))
        return task, blocker

    # New tasks

    async def check_task(self, scope: Scope, args: dict[str, Any]) -> None:
        title, body = args["title"], args["body"]
        if not title.strip() or "\n" in title or len(title) > MAX_TITLE:
            raise ToolError(f"the title is one line of at most {MAX_TITLE} characters")
        if not body.strip():
            raise ToolError("the body is empty")
        # The coding agent would read them, and the person approving only their codes.
        if any(approvals.visible(t) != t for t in (title, body)):
            raise ToolError("the text has invisible or control characters: write it without them")
        async with _session() as s:
            await self._room_for(s, scope, title)

    async def propose_task(self, scope: Scope, args: dict[str, Any]) -> Effect:
        await self.check_task(scope, args)
        async with _session() as s:
            project = await self._room_for(s, scope, args["title"])
            # The action's id is the task's, so that `verify` finds exactly what this action made.
            s.add(WorkItem(
                id=scope.action, project_id=project.id, kind="story", title=args["title"], body=args["body"],
                workflow="story", source={"external": True, "employee": scope.employee},
            ))  # fmt: skip
            await s.commit()
        return Effect(f"{args['title']!r} is in the backlog, not started", ref=scope.action)

    async def verify_task(self, scope: Scope, args: dict[str, Any]) -> Effect | None:
        async with _session() as s:
            task = await s.get(WorkItem, scope.action)
        return Effect("the task is on the board", ref=task.id) if task else None

    async def _room_for(self, s: AsyncSession, scope: Scope, title: str) -> Project:
        """The project, if a task of this title can be added to it."""
        project = await s.scalar(select(Project).where(Project.slug == scope.project))
        if project is None or not project.repo:
            raise ToolError("the project has no repository: there is no code to write a task for")
        same = title.strip().casefold()
        for task in await self._unfinished(s, scope):
            if task.title.strip().casefold() == same:
                raise ToolError(f"there is such a task already: {task.id}")
        return project

    # Which tasks

    def _finished(self, item: WorkItem) -> bool:
        wf = self.workflows.get(item.workflow)
        return item.state is not None and (wf is None or bool(wf.states[item.state].terminal))

    async def _unfinished(self, s: AsyncSession, scope: Scope) -> list[WorkItem]:
        rows = await s.scalars(
            select(WorkItem)
            .join(Project, Project.id == WorkItem.project_id)
            .where(Project.slug == scope.project, WorkItem.employee_id.is_(None), WorkItem.kind != "epic")
            .order_by(WorkItem.created_at, WorkItem.id)
        )
        return [i for i in rows if not self._finished(i)]

    async def _task(self, s: AsyncSession, scope: Scope, task_id: str, lock: bool = False) -> WorkItem:
        query = (
            select(WorkItem)
            .join(Project, Project.id == WorkItem.project_id)
            .where(Project.slug == scope.project, WorkItem.id == task_id, WorkItem.employee_id.is_(None))
        )
        task = await s.scalar(query.with_for_update(of=WorkItem) if lock else query)
        if task is None:
            raise ToolError(f"no task {task_id[:40]!r}: use an id that list_tasks shows")
        return task

    async def _named(
        self, s: AsyncSession, scope: Scope, task_id: str, title: str, lock: bool = False
    ) -> WorkItem:
        """An unfinished task under the title the person will read."""
        task = await self._task(s, scope, task_id, lock)
        if task.title != title:
            raise ToolError(f"the title of {task_id} is {task.title!r}: give it exactly")
        if self._finished(task):
            raise ToolError(f"{task.title!r} is finished")
        return task


def _outsiders(task: WorkItem) -> bool:
    """Whether its text may be an outsider's. Starting the task was confirmed, perhaps; the text is still theirs."""
    return bool((task.source or {}).get("external"))


@asynccontextmanager
async def _session() -> AsyncIterator[AsyncSession]:
    # A connection of its own: tools run in whatever process and event loop calls them, and rarely.
    db = Database(settings.database_url)
    try:
        async with db.session() as s:
            yield s
    finally:
        await db.dispose()


async def _no_dispatch(item_id: str, version: int) -> None:
    raise RuntimeError("the board connector starts nothing")


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def create() -> Board:
    return Board()
