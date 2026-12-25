"""Declarative workflows: deterministic state machines whose transitions are agent tasks.

The agent never picks the next step. An agent state returns a verdict (a value of an
enum enforced through structured output, or `done`), an action returns `done`/`error`,
a human state returns the chosen option; `next` maps that verdict to the next state.
An agent run that ends without a result gives its failure reason instead (`turn_limit`,
`budget`, `verify_failed`, `restart_limit`, ... see `models.FailureReason`).
Anything unmapped — including `error` — falls back to `next.error`, then to `failed`.

Every state is exactly one of:
  agent:    run a role's prompt in the item's workspace (optionally followed by verify)
  action:   a built-in harness step, e.g. open_pr
  check:    poll an external condition, e.g. ci (GitHub checks on the PR head)
  human:    wait for a person to pick one of `options`; an optional `watch` check polls
            meanwhile and answers on their behalf once it knows the outcome (e.g. merge)
  terminal: the item is finished with the given outcome

An `employee` workflow is either the work of whoever the task is given to (duty.yaml), or a process:
each agent state names its own `employee` and says what the `task` of that step is. The steps share one
item: its budget, its people's answers and the results of the steps before, one artifact per state.
"""

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from .models import FailureReason

Outcome = Literal["succeeded", "failed", "cancelled"]
ERROR = "error"
DONE = "done"
KINDS = ("agent", "action", "check", "human", "terminal")
CHECK_OUTCOMES = ["passed", "failed", "preexisting", "no_checks", "timeout"]
STEP_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
RESERVED_ARTIFACTS = {"error", "harness_issues", "ci_rerun"}
FAILURE_REASONS = [r.value for r in FailureReason]


class State(BaseModel):
    agent: str | None = None  # role name → prompts/<role>.md
    action: str | None = None
    check: str | None = None
    human: str | None = None  # the question
    # agent, in a process: slug of the employee of the item's project who does this step, and what
    # there is to do in it.
    employee: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    task: str | None = None
    watch: str | None = None  # human: a check polled while waiting; its verdict must be an option
    terminal: Outcome | None = None

    verdicts: list[str] = []  # agent/action: allowed verdicts; empty = success is `done`
    options: list[str] = []  # human: allowed answers
    verify: bool = False  # agent: run the project's verify command, feeding failures back
    resume: bool = False  # agent: continue this role's previous session on the item
    model: str | None = None
    effort: str | None = None
    disallowed_tools: list[str] = []
    # agent: put the branch's commits and diff against the base into the prompt, so the role
    # doesn't spend its first turns fetching them (a reviewer).
    diff: bool = False
    # agent: the role may not change the code. Whatever it changes is put back when it ends, and
    # an action it leads to publishes exactly the commit it saw.
    read_only: bool = False
    # agent: the answer also lists the files the plan touches, compared with the diff for `diff` states.
    scope: bool = False
    # agent: the answer may propose project memory (memory.NOTES_SCHEMA). Default: roles with verdicts.
    notes: bool | None = None
    # check: give up with `timeout` after this long; `no_checks` if nothing reported within grace.
    timeout_seconds: int = Field(default=3600, ge=1)
    grace_seconds: int = Field(default=300, ge=0)

    next: dict[str, str] = {}
    # Loop guard: entering this state more often sends the item to `on_exhausted`.
    max_visits: int | None = Field(default=None, ge=1)
    on_exhausted: str = "failed"

    @property
    def kind(self) -> str:
        return next(k for k in KINDS if getattr(self, k))

    @property
    def proposes_notes(self) -> bool:
        return self.notes if self.notes is not None else bool(self.agent and self.verdicts)

    @property
    def runs_on_worker(self) -> bool:
        return self.kind in ("agent", "action")

    def outcomes(self) -> list[str]:
        match self.kind:
            case "agent":
                return (self.verdicts or [DONE]) + FAILURE_REASONS + [ERROR]
            case "action":
                return (self.verdicts or [DONE]) + [ERROR]
            case "check":
                return CHECK_OUTCOMES + [ERROR]
            case "human":
                return self.options
        return []

    @model_validator(mode="after")
    def _check(self) -> "State":
        kinds = [k for k in KINDS if getattr(self, k)]
        if len(kinds) != 1:
            raise ValueError(f"a state must be exactly one of {'/'.join(KINDS)}, got {kinds}")
        if self.watch and not self.human:
            raise ValueError("`watch` only applies to human states")
        if self.human and not self.options:
            raise ValueError("a human state needs options")
        if self.diff and not self.agent:
            raise ValueError("`diff` only applies to agent states")
        if self.read_only and not self.agent:
            raise ValueError("`read_only` only applies to agent states")
        if self.notes is not None and not self.agent:
            raise ValueError("`notes` only applies to agent states")
        if self.employee and not self.agent:
            raise ValueError("`employee` only applies to agent states")
        if bool(self.employee) != bool(self.task and self.task.strip()):
            raise ValueError("`employee` and `task` go together")
        if self.scope and not (self.agent and self.verdicts):
            raise ValueError("`scope` only applies to agent states with verdicts")
        return self


class Workflow(BaseModel):
    name: str
    description: str = ""
    # The work of virtual employees: its agent steps run as the item's employee, in an empty
    # directory instead of a clone. Nothing in it may need a repository.
    employee: bool = False
    initial: str
    states: dict[str, State]

    @model_validator(mode="after")
    def _check(self) -> "Workflow":
        names = set(self.states)
        if self.initial not in names:
            raise ValueError(f"initial state {self.initial!r} is not defined")
        if "failed" not in names or self.states["failed"].terminal != "failed":
            raise ValueError("a workflow needs a terminal `failed` state (the fallback)")
        if not any(s.terminal == "cancelled" for s in self.states.values()):
            raise ValueError("a workflow needs a terminal state with outcome `cancelled`")
        if self.employee:
            for name, st in self.states.items():
                if st.action or st.check or st.watch or st.verify or st.diff or st.read_only or st.scope:
                    raise ValueError(f"{name}: an employee workflow has no actions, checks or repo options")
        self._check_process()
        for name, st in self.states.items():
            for verdict, target in st.next.items():
                if target not in names:
                    raise ValueError(f"{name}: {verdict} → unknown state {target!r}")
                if verdict not in st.outcomes():
                    raise ValueError(f"{name}: {verdict!r} is not an outcome of this state")
            if st.on_exhausted not in names:
                raise ValueError(f"{name}: on_exhausted → unknown state {st.on_exhausted!r}")
            if st.human and (missing := set(st.options) - set(st.next)):
                raise ValueError(f"{name}: options without a transition: {sorted(missing)}")
            if st.terminal and st.next:
                raise ValueError(f"{name}: terminal states have no transitions")
        return self

    def _check_process(self) -> None:
        if not self.is_process:
            return
        if not self.employee:
            raise ValueError("steps can only name employees in an `employee` workflow")
        for name, st in self.states.items():
            if not st.agent:
                continue
            if not st.employee:
                raise ValueError(f"{name}: either every agent state names its employee, or none does")
            # A step's result is an artifact with the state's name.
            if not STEP_NAME.fullmatch(name) or name in RESERVED_ARTIFACTS:
                raise ValueError(f"{name}: not a name for a step (lowercase letters, digits, _)")
        if not self.states[self.initial].agent:
            raise ValueError("a process starts with the step of an employee")

    @property
    def is_process(self) -> bool:
        """Whether its steps name their employees, instead of the task."""
        return any(st.employee for st in self.states.values())

    def cast(self) -> list[str]:
        """Slugs of the employees a process needs, in order of appearance."""
        return list(dict.fromkeys(st.employee for st in self.states.values() if st.employee))

    def redone_from(self, state: str) -> set[str]:
        """The agent states that run once `state` is entered, itself included, up to where a person
        is asked: whatever they made before is made anew."""
        seen: set[str] = set()
        todo = [state]
        while todo:
            name = todo.pop()
            if name not in seen and self.states[name].agent:
                seen.add(name)
                todo.extend(self.states[name].next.values())
        return seen

    def decide(self, state: str, verdict: str) -> str:
        st = self.states[state]
        return st.next.get(verdict) or st.next.get(ERROR) or "failed"

    @property
    def cancelled_state(self) -> str:
        return next(n for n, s in self.states.items() if s.terminal == "cancelled")


def verdict_schema(
    verdicts: list[str],
    notes: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    issues: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """No `verdicts`: the answer has no verdict field (a role whose success is `done`).
    `notes`: the JSON schema of an optional field for proposing project memory (memory.NOTES_SCHEMA).
    `files`: the schema of a required field for the plan's files (scope.FILES_SCHEMA).
    `issues`: the schema of an optional field for reporting harness problems (steps.ISSUES_SCHEMA)."""
    return {
        "type": "object",
        "properties": {
            **({"verdict": {"type": "string", "enum": verdicts}} if verdicts else {}),
            "summary": {"type": "string", "description": "Markdown: what you found or did and why."},
            **({"files": files} if files else {}),
            **({"notes": notes} if notes else {}),
            **({"harness_issues": issues} if issues else {}),
        },
        "required": [*(["verdict"] if verdicts else []), "summary", *(["files"] if files else [])],
        "additionalProperties": False,
    }


def load_workflows(directory: Path) -> dict[str, Workflow]:
    workflows = {}
    for path in sorted(directory.glob("*.yaml")):
        wf = Workflow.model_validate(yaml.safe_load(path.read_text()))
        workflows[wf.name] = wf
    return workflows
