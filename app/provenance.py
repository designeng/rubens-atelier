"""What employees' agents read: the journal, and what an action may be based on.

Every reading call of a connector's tool is noted down before the agent gets its result (toolbox._wrap),
with the sources the tool names (connectors.Source): where the text comes from, whether outsiders may
have written it, whose data it is. The text itself is not kept here.

An action proposed later carries a copy of what had been read by then, so that the person who approves
sees it. That is everything read in the same task, by colleagues in earlier steps too, since their
results are in the agent's prompt; in a chat, everything since the topic began. Whether the agent
really used a source nobody can tell: the list says what it could have used. It holds only what came
through connectors, not the words of the task or of the colleague in the chat.
"""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .connectors import Reading, Source
from .db import Database, Employee, EmployeeRead, Project
from .models import ActionOrigin

MAX_LABEL = 300  # characters of a title, a ref or an owner: a subject line can be of any length


def sources_of(result: Any, args: dict[str, Any]) -> tuple[Source, ...]:
    """A tool that doesn't say where its text comes from may repeat anybody's."""
    if isinstance(result, Reading):
        return result.sources
    return (Source(", ".join(f"{k}: {v}" for k, v in args.items()) or "-"),)


async def note(
    db: Database, project: str, employee: str, origin: ActionOrigin, connector: str, tool: str,
    sources: Iterable[Source],
) -> None:
    async with db.session() as s:
        who = await s.scalar(
            select(Employee.id)
            .join(Project, Project.id == Employee.project_id)
            .where(Project.slug == project, Employee.slug == employee)
        )
        if who is None:
            raise LookupError("no such employee")
        s.add_all(
            EmployeeRead(
                employee_id=who, item_id=origin.item_id, conversation_id=origin.conversation_id, step=origin.step,
                connector=connector, tool=tool, title=_label(source.title), outside=source.outside,
                ref=_label(source.ref), owner=_label(source.owner),
            )
            for source in sources
        )
        await s.commit()


async def before(s: AsyncSession, origin: ActionOrigin) -> list[dict[str, Any]]:
    """What has been read so far where `origin` is, each source once, in the order first read."""
    query = select(EmployeeRead, Employee.slug).join(Employee, Employee.id == EmployeeRead.employee_id)
    if origin.item_id:
        query = query.where(EmployeeRead.item_id == origin.item_id)
    else:
        query = query.where(EmployeeRead.conversation_id == origin.conversation_id)
        if origin.since:
            query = query.where(EmployeeRead.created_at >= origin.since)
    found: dict[tuple[Any, ...], dict[str, Any]] = {}
    for read, employee in await s.execute(query.order_by(EmployeeRead.id)):
        source = {
            "employee": employee, "tool": f"{read.connector}.{read.tool}", "title": read.title,
            "outside": read.outside, "ref": read.ref, "owner": read.owner,
        }
        found.setdefault(tuple(source.values()), source)
    return list(found.values())


def _label(text: str) -> str:
    """One line, whatever an outsider put into it."""
    text = " ".join(str(text).replace("\0", "").split())
    return text if len(text) <= MAX_LABEL else f"{text[:MAX_LABEL]}…"
