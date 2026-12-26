"""An employee's connectors as MCP servers for its agent. They live in the worker's process (the
SDK carries the calls over its pipe to Claude Code), so credentials never reach the agent.

The agent's call runs a tool only if the tool reads, and what it read is noted down (see provenance.py).
A call of one that changes something becomes an
action for a person to approve (see approvals.py); `execute` runs it afterwards."""

import asyncio
import copy
import logging
from dataclasses import replace
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server

from . import approvals, provenance
from .approvals import TOOL_TIMEOUT_SECONDS
from .config import settings
from .connectors import RESERVED, Connector, Effect, Scope, Tool, ToolError, load
from .db import Database, Employee, EmployeeAction, Project
from .models import ActionOrigin, EmployeeRef

log = logging.getLogger(__name__)

MAX_RESULT = 20_000  # characters: a tool's answer is re-read on every later request

PROPOSAL = (
    "\n\nCalling this changes nothing yet: it proposes the action to a person, with exactly these "
    "arguments. It is carried out only if the person approves."
)

# Loaded on import, so that a misconfigured connector stops the services at startup.
plugins: dict[str, Connector] = load(settings.connectors)


def missing(names: list[str]) -> list[str]:
    return [n for n in names if n not in plugins]


def writing_tools(connectors: list[str]) -> dict[str, Tool]:
    """The connectors' tools that change things, by `<connector>.<tool>`."""
    return {
        f"{name}.{tool.name}": tool
        for name in connectors
        if name in plugins
        for tool in plugins[name].tools
        if tool.effect != "read"
    }


def actions_of(employee: Employee) -> list[str]:
    """The writing tools the employee may propose to use."""
    return [name for name in writing_tools(employee.connectors) if approvals.permitted(employee, name)]


def reference(project: str, employee: Employee, origin: ActionOrigin) -> EmployeeRef:
    return EmployeeRef(
        project=project, slug=employee.slug, connectors=employee.connectors, settings=employee.settings,
        actions=actions_of(employee), origin=origin,
    )


def servers(employee: EmployeeRef) -> tuple[dict[str, McpSdkServerConfig], list[str]]:
    """The employee's MCP servers and the names under which its agent may call their tools."""
    if gone := missing(employee.connectors):
        raise RuntimeError(f"connectors not loaded on this worker (HARNESS_CONNECTORS): {', '.join(gone)}")
    offered: dict[str, list[SdkMcpTool]] = {}
    for name in dict.fromkeys(employee.connectors):
        scope = Scope(employee.project, employee.slug, settings=employee.settings.get(name, {}))
        for tool in plugins[name].tools:
            if tool.effect == "read":
                offered.setdefault(name, []).append(_wrap(name, tool, scope, employee.origin))
            elif employee.origin and f"{name}.{tool.name}" in employee.actions:
                offered.setdefault(name, []).append(_proposal(name, tool, scope, employee.origin))
                offered.setdefault(RESERVED, [_withdrawal(employee.project, employee.slug, employee.origin)])
    configs = {name: create_sdk_mcp_server(name, tools=tools) for name, tools in offered.items()}
    return configs, [f"mcp__{name}__{tool.name}" for name, tools in offered.items() for tool in tools]


def _wrap(connector: str, tool: Tool, scope: Scope, origin: ActionOrigin | None = None) -> SdkMcpTool:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
                text = await tool.run(scope, args)
        except ToolError as e:
            return _result(str(e), error=True)
        except Exception as e:
            # Only the type: the text may hold a URL with a token in it.
            log.warning("connector %s: %s failed for %s: %s", connector, tool.name, scope, type(e).__name__)
            return _result(f"{tool.name} failed: {type(e).__name__}", error=True)
        if origin and (sources := provenance.sources_of(text, args)):
            # First the note, then the text: an action must not rest on something its card doesn't name.
            db = Database(settings.database_url)
            try:
                async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
                    await provenance.note(db, scope.project, scope.employee, origin, connector, tool.name, sources)
            except Exception:
                log.exception("%s.%s: what was read could not be noted down", connector, tool.name)
                return _result(f"{tool.name} failed: the journal of what you read is not available", error=True)
            finally:
                await db.dispose()
        return _result(_cut(str(text)))

    return SdkMcpTool(tool.name, tool.description, tool.input_schema, handler)


def _proposal(connector: str, tool: Tool, scope: Scope, origin: ActionOrigin) -> SdkMcpTool:
    async def call(db: Database, args: dict[str, Any]) -> str:
        if tool.prepare:
            args = tool.prepare(scope, copy.deepcopy(args))
        if tool.check:
            await tool.check(scope, copy.deepcopy(args))
        action, new = await approvals.propose(
            db, scope.project, scope.employee, origin, connector, tool.name, args
        )
        if new:
            return (
                f"Action #{approvals.short_id(action)} is recorded and waits for a person's approval. It has NOT been "
                "carried out, so don't say it has. Its result won't reach you during this run: don't wait for it."
            )
        return "Exactly this is proposed already; nothing was added.\n\n" + approvals.record(action)

    return SdkMcpTool(tool.name, tool.description + PROPOSAL, tool.input_schema, _journalled(tool.name, call))


def _withdrawal(project: str, employee: str, origin: ActionOrigin) -> SdkMcpTool:
    async def call(db: Database, args: dict[str, Any]) -> str:
        action = await approvals.withdraw_own(db, project, employee, origin, args["action"])
        return f"Action #{approvals.short_id(action)} is withdrawn, nobody can approve it any more."

    schema = {
        "type": "object",
        "properties": {"action": {"type": "string", "description": "Its id, at least the first 8 characters"}},
        "required": ["action"],
        "additionalProperties": False,
    }
    description = "Take back an action you proposed that still waits for approval, e.g. to propose a corrected one."
    return SdkMcpTool("withdraw", description, schema, _journalled("withdraw", call))


def _journalled(name: str, call: Any) -> Any:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        # A connection of its own: the runner has none, and calls are rare.
        db = Database(settings.database_url)
        try:
            async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
                return _result(await call(db, args))
        except (approvals.Refused, ToolError) as e:
            return _result(f"Nothing was recorded: {e}", error=True)
        except Exception as e:
            log.exception("%s: the journal failed", name)
            return _result(f"{name} failed: {type(e).__name__}. It may not be recorded.", error=True)
        finally:
            await db.dispose()

    return handler


def _scope(project: str, employee: Employee, connector: str, action: str = "") -> Scope:
    return Scope(project, employee.slug, action, employee.settings.get(connector, {}))


async def execute(db: Database, action_id: str) -> bool:
    """Carry out an approved action. Safe to call any number of times, from any process: only one
    call gets to run the tool. False if it wasn't this one."""
    async with db.session() as s:
        action = await s.get(EmployeeAction, action_id)
    if action is None or action.status != approvals.APPROVED:
        return False
    name = approvals.name_of(action)
    tool = writing_tools([action.connector]).get(name)
    limit = tool.daily_limit if tool else None
    claimed = await approvals.begin(
        db,
        action_id,
        None if tool else f"{name} is not loaded (HARNESS_CONNECTORS)",
        lambda project, employee: limit(_scope(project, employee, action.connector)) if limit else None,
        tool.shares_limit if tool else (),
    )
    if claimed is None or tool is None:
        return False
    action, project, employee = claimed
    scope = _scope(project, employee, action.connector, action.id)
    source: approvals.Source = "response"
    result: str | Effect
    try:
        async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
            done = await tool.run(scope, copy.deepcopy(action.args))
        status, result = approvals.DONE, _effect(done)
    except ToolError as e:
        status, result = approvals.FAILED, str(e)
    except Exception as e:
        # The request may have got through. Only the type: the text may hold a token.
        status, result = approvals.UNKNOWN, type(e).__name__
        if proof := await _proof(tool, scope, action):
            status, result, source = approvals.DONE, proof, "lookup"
    for delay in (1, 5, None):
        try:
            await approvals.finish(db, action_id, status, result, source)
            break
        except Exception:
            # Without this it stays `executing`, and `sweep` will call its outcome unknown.
            log.exception("action %s: %s, but the journal could not be written", action_id, status)
            if delay is not None:
                await asyncio.sleep(delay)
    return True


async def _proof(tool: Tool, scope: Scope, action: EmployeeAction) -> Effect | None:
    """What proves that an action of unknown outcome was carried out, if the tool can tell."""
    if tool.verify is None:
        return None
    try:
        async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
            proof = await tool.verify(scope, copy.deepcopy(action.args))
    except Exception as e:
        log.warning("action %s: its outcome could not be looked up: %s", action.id, type(e).__name__)
        return None
    return _effect(proof) if proof else None


async def recheck(db: Database) -> list[str]:
    """Look up what became of the actions whose outcome is unknown since a moment ago; the ones that
    turned out to be done. The others stay with the person: no proof doesn't mean it wasn't done."""
    found = []
    for action_id in await approvals.uncertain(db):
        async with db.session() as s:
            action = await s.get_one(EmployeeAction, action_id)
            project = await s.get_one(Project, action.project_id)
            employee = await s.get_one(Employee, action.employee_id)
        tool = writing_tools([action.connector]).get(approvals.name_of(action))
        scope = _scope(project.slug, employee, action.connector, action.id)
        if tool and (proof := await _proof(tool, scope, action)):
            await approvals.finish(db, action_id, approvals.DONE, proof, "lookup")
            found.append(action_id)
    return found


def _effect(done: str | Effect) -> Effect:
    effect = done if isinstance(done, Effect) else Effect(str(done))
    return replace(effect, text=_cut(effect.text))


def _cut(text: str) -> str:
    if len(text) <= MAX_RESULT:
        return text
    return f"{text[:MAX_RESULT]}\n[{len(text) - MAX_RESULT} more characters left out]"


def _result(text: str, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": error}
