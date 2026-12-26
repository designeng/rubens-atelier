"""Connectors: plugins that give virtual employees tools to work with (see app/employees.py).

A plugin is a module with a `create()` function that returns a Connector. HARNESS_CONNECTORS lists
the ones to load: a bare name is a module of this package (`knowledge`), a dotted one any importable
module (`acme_harness.crm`). As with notification channels, a plugin reads its own settings and
`create()` raises if they are incomplete, so a misconfigured one stops the services at startup.
Each employee then names the loaded connectors it may use.

Tools run in the worker's process, not in the agent's: the agent sees names, arguments and results,
never a connector's credentials. A tool gets the Scope it is called for from the harness, not from
the agent, so it can confine itself to that project's data whatever the agent asks for.

A tool with effect="write" is never run by the agent: its call becomes an action that a person
approves and the harness runs, once (see app/approvals.py). An employee may propose only the ones
its permissions name.

What a tool reads is noted down before the agent gets it (see app/provenance.py): a person who approves
an action sees what its author had read. So a tool that reads returns a Reading, which names its sources.
One that returns a plain string is taken to repeat the words of outsiders.

A connector may let every employee be set up differently: it declares `settings_model`, the board and
the API check an employee's settings against it, and the tools get them with the Scope.
"""

import importlib
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
RESERVED = "actions"  # the harness's own tools for employees that may propose actions


class ToolError(Exception):
    """Something the agent should read and act on ("no such document"). Its text is shown to the
    agent, stored and logged, so no secrets in it. Of any other exception the agent sees only the type.

    From a tool that writes it also means: nothing was changed. Whenever that isn't certain (a timeout,
    a broken connection, a 5xx answer), let another exception through: a person will check."""


@dataclass(frozen=True)
class Scope:
    """Whom a tool works for."""

    project: str  # slug
    employee: str  # slug
    action: str = ""  # id of the action a writing tool is called for; "" while it is only being proposed
    # The employee's settings for this connector, as `settings_model` dumps them; {} = never set.
    settings: dict[str, Any] = field(default_factory=dict, repr=False)  # repr: scopes get logged


@dataclass(frozen=True)
class Effect:
    """What a tool that writes has changed: kept as the action's receipt (see approvals.py)."""

    text: str  # for the person who approved it and for the agent
    ref: str = ""  # what was created or changed, as the outside system names it: "Note/65f0", a Message-ID
    version: str = ""  # the version the change produced, if the system counts them
    # False: what `verify` found fits the action, but somebody else may have done the same.
    exact: bool = True

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True)
class Source:
    """Where something an agent read comes from."""

    title: str  # for the person who approves, one line: who wrote it and about what, or what was searched for
    # May it hold the words of people outside the team (a letter, a CRM record)? When in doubt, yes.
    outside: bool = True
    ref: str = ""  # the thing itself, as the outside system names it: "Opportunity/65f0"
    owner: str = ""  # whose data it is, an address or a company; "" = nobody's in particular, or several


class Reading(str):
    """What a tool that reads returns: the text for the agent, and its sources. No sources: it
    repeats nothing ("Nothing found.")."""

    sources: tuple[Source, ...]

    def __new__(cls, text: str, *sources: Source) -> "Reading":
        self = super().__new__(cls, text)
        self.sources = sources
        return self


@dataclass(frozen=True)
class Original:
    """What an action answers, for the person who approves it. Somebody else's words: shown as plain
    text, not part of what is approved."""

    fields: list[tuple[str, str]]  # who sent it, when, about what
    text: str


@dataclass(frozen=True)
class Tool:
    name: str  # [a-z][a-z0-9_]*, unique within the connector
    description: str  # for the agent: what it does and when to use it
    input_schema: dict[str, Any]  # JSON schema of the arguments, an object
    # The result is shown to the agent; of a tool that writes, to the person who approved it as well.
    # A tool that reads should return a Reading, one that writes an Effect, so that the receipt says
    # what exactly was changed.
    run: Callable[[Scope, dict[str, Any]], Awaitable[str | Effect]]
    effect: Literal["read", "write"]  # write: changes anything outside the harness
    # For tools that write, both optional and changing nothing themselves:
    # raises ToolError if the action couldn't work, before it is proposed to a person;
    check: Callable[[Scope, dict[str, Any]], Awaitable[None]] | None = None
    # looks up whether an action of unknown outcome was carried out: what proves it, or None if nothing does.
    verify: Callable[[Scope, dict[str, Any]], Awaitable[str | Effect | None]] | None = None
    # completes the arguments before they are recorded, so that a person approves them as they will be used;
    prepare: Callable[[Scope, dict[str, Any]], dict[str, Any]] | None = None
    # how many actions of this tool the employee may have carried out in 24 hours, None = no limit.
    daily_limit: Callable[[Scope], int | None] | None = None
    # other tools of the connector whose actions count towards the same limit.
    shares_limit: tuple[str, ...] = ()
    # For a tool that answers something: reads it now, for the person who approves. Changes nothing;
    # raises ToolError if it isn't there or the employee may not see it.
    original: Callable[[Scope, dict[str, Any]], Awaitable[Original]] | None = None


class Connector(Protocol):
    name: str  # stored with the employees that use it: renaming takes it away from them
    secret_env: Sequence[str]  # variables to drop from the environment agents' processes inherit
    tools: Sequence[Tool]
    # Optional, not every connector has it: `settings_model: type[pydantic.BaseModel]`, every field with a default.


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
    if connector.name == RESERVED:
        raise ValueError(f"HARNESS_CONNECTORS: the name {RESERVED!r} is taken by the harness")
    if odd := [t.name for t in connector.tools if t.effect not in ("read", "write")]:
        raise ValueError(f"HARNESS_CONNECTORS: {connector.name}: effect must be read or write ({', '.join(odd)})")
