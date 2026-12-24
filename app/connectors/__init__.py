"""Connectors: plugins that give virtual employees tools to work with (see app/employees.py).

A plugin is a module with a `create()` function that returns a Connector. HARNESS_CONNECTORS lists
the ones to load: a bare name is a module of this package (`knowledge`), a dotted one any importable
module (`acme_harness.crm`). As with notification channels, a plugin reads its own settings and
`create()` raises if they are incomplete, so a misconfigured one stops the services at startup.
Each employee then names the loaded connectors it may use.

Tools run in the worker's process, not in the agent's: the agent sees names, arguments and results,
never a connector's credentials. A tool gets the Scope it is called for from the harness, not from
the agent, so it can confine itself to that project's data whatever the agent asks for.

Only tools that read are accepted for now. A step can run again after a crash, so a tool that
changes something (sends a letter, edits a deal) needs a journal against repeats and a person's
approval first; until both exist, a connector with such a tool is refused at startup.
"""

import importlib
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")


class ToolError(Exception):
    """Something the agent should read and act on ("no such document"). Its text is shown to the
    agent, stored and logged, so no secrets in it. Of any other exception the agent sees only the type."""


@dataclass(frozen=True)
class Scope:
    """Whom a tool works for."""

    project: str  # slug
    employee: str  # slug


@dataclass(frozen=True)
class Tool:
    name: str  # [a-z][a-z0-9_]*, unique within the connector
    description: str  # for the agent: what it does and when to use it
    input_schema: dict[str, Any]  # JSON schema of the arguments, an object
    run: Callable[[Scope, dict[str, Any]], Awaitable[str]]
    effect: Literal["read", "write"]  # write: changes anything outside the harness


class Connector(Protocol):
    name: str  # stored with the employees that use it: renaming takes it away from them
    secret_env: Sequence[str]  # variables to drop from the environment agents' processes inherit
    tools: Sequence[Tool]


def load(names: Iterable[str]) -> dict[str, Connector]:
    loaded: dict[str, Connector] = {}
    for name in names:
        module = importlib.import_module(name if "." in name else f"{__name__}.{name}")
        connector: Connector = module.create()
        _check(connector)
        if connector.name in loaded:
            raise ValueError(f"HARNESS_CONNECTORS: two connectors are named {connector.name!r}")
        loaded[connector.name] = connector
    return loaded


def _check(connector: Connector) -> None:
    tools = [t.name for t in connector.tools]
    for name in (connector.name, *tools):
        # The two make up the agent's tool name, mcp__<connector>__<tool>.
        if not _NAME.fullmatch(name) or "__" in name:
            raise ValueError(f"HARNESS_CONNECTORS: bad connector or tool name {name!r}")
    if len(set(tools)) != len(tools):
        raise ValueError(f"HARNESS_CONNECTORS: {connector.name} has two tools of the same name")
    if writing := [t.name for t in connector.tools if t.effect != "read"]:
        raise ValueError(
            f"HARNESS_CONNECTORS: {connector.name} has tools that change things ({', '.join(writing)}); "
            "only reading ones are supported until actions can be approved by a person"
        )
