"""Virtual employees: agents with a role that do a project's tasks without a repository.

An employee is a role (prompts/employees/<role>.md), instructions of its own, connectors (its only
tools, see app/connectors/) and a model. It gets work as items of an `employee` workflow
(workflows/duty.yaml), so the queue, budgets, the inbox and transcripts work as for stories.

Its memory is the project's notes plus its own: what it learns stays with it until a person decides
otherwise, and like any proposed note reaches prompts only once a person has approved it.
"""

from datetime import datetime
from string import Template
from typing import Annotated

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import toolbox
from .board_api.deps import Db, _project
from .board_api.schemas import ModelName, Orm
from .config import settings
from .db import Employee
from .providers import CODEX, route

router = APIRouter()

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
MAX_INSTRUCTIONS = 20_000


def roles() -> list[str]:
    return sorted(p.stem for p in (settings.prompts_dir / "employees").glob("*.md"))


def role_text(employee: Employee) -> str:
    if employee.role not in roles():
        raise RuntimeError(f"employee {employee.slug}: no prompt for role {employee.role!r}")
    text = (settings.prompts_dir / "employees" / f"{employee.role}.md").read_text().strip()
    if employee.instructions.strip():
        text += f"\n\nWhat this team asks of you in particular:\n{employee.instructions.strip()}"
    return text


def render_prompt(template: str, employee: Employee, project: str) -> str:
    fields = {"employee": employee.name, "project": project, "role": role_text(employee)}
    return Template(template).safe_substitute(fields)


class EmployeeIn(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    name: Name
    role: str = Field(description="One of GET /employees/options")
    instructions: str = Field(default="", max_length=MAX_INSTRUCTIONS)
    connectors: list[str] = Field(default_factory=list, max_length=20)
    model: ModelName | None = None


class EmployeePatch(BaseModel):
    """Fields left out stay; applies from the employee's next agent run. `active: false` keeps
    new tasks from starting, tasks in progress go on. null is only for `model`: back to the default."""

    model_config = ConfigDict(extra="forbid")

    name: Name = Field(default=None)
    role: str = Field(default=None)
    instructions: str = Field(default=None, max_length=MAX_INSTRUCTIONS)
    connectors: list[str] = Field(default=None, max_length=20)
    model: ModelName | None = None
    active: bool = Field(default=None)


class EmployeeOut(Orm):
    id: str
    project_id: str
    slug: str
    name: str
    role: str
    instructions: str
    connectors: list[str]
    model: str | None
    active: bool
    created_at: datetime


class ConnectorOut(BaseModel):
    name: str
    tools: dict[str, str] = Field(description="Description by tool name")


class OptionsOut(BaseModel):
    roles: list[str]
    connectors: list[ConnectorOut]


def _refuse(why: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, why)


def _check(fields: dict) -> dict:
    if "role" in fields and fields["role"] not in roles():
        raise _refuse(f"unknown role {fields['role']!r}, there are: {', '.join(roles())}")
    if "connectors" in fields:
        fields["connectors"] = list(dict.fromkeys(fields["connectors"]))
        if gone := toolbox.missing(fields["connectors"]):
            raise _refuse(f"connectors not loaded (HARNESS_CONNECTORS): {', '.join(gone)}")
    if fields.get("model") and route(fields["model"]).provider == CODEX:
        raise _refuse("employees run on Claude Code only, not on codex/ models")
    return fields


@router.get("/employees/options")
async def employee_options() -> OptionsOut:
    """What an employee can be given: the roles there are prompts for and the loaded connectors."""
    return OptionsOut(
        roles=roles(),
        connectors=[
            ConnectorOut(name=c.name, tools={t.name: t.description for t in c.tools})
            for c in toolbox.plugins.values()
        ],
    )


@router.get("/projects/{slug}/employees")
async def list_employees(slug: str, db: Db) -> list[EmployeeOut]:
    project = await _project(db, slug)
    async with db.session() as s:
        rows = await s.scalars(select(Employee).where(Employee.project_id == project.id).order_by(Employee.slug))
        return [EmployeeOut.model_validate(e) for e in rows]


@router.post("/projects/{slug}/employees", status_code=status.HTTP_201_CREATED)
async def create_employee(slug: str, body: EmployeeIn, db: Db) -> EmployeeOut:
    project = await _project(db, slug)
    employee = Employee(project_id=project.id, **_check(body.model_dump()))
    async with db.session() as s:
        s.add(employee)
        try:
            await s.commit()
        except IntegrityError:
            raise HTTPException(status.HTTP_409_CONFLICT, "the project has an employee with this slug") from None
    return EmployeeOut.model_validate(employee)


@router.patch("/employees/{employee_id}")
async def update_employee(employee_id: str, body: EmployeePatch, db: Db) -> EmployeeOut:
    fields = body.model_dump(exclude_unset=True)
    if nulls := [k for k, v in fields.items() if v is None and k != "model"]:
        raise _refuse(f"{', '.join(nulls)} cannot be null")
    fields = _check(fields)
    async with db.session() as s:
        employee = await s.get(Employee, employee_id)
        if employee is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "employee not found")
        for field, value in fields.items():
            setattr(employee, field, value)
        await s.commit()
        return EmployeeOut.model_validate(employee)
