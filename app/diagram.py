"""A workflow as a diagram for people: what the board draws for a process.

It is computed from the workflow the engine runs, so it can't say anything else. What every step has
anyway is left out or folded: retries, stopping, and the questions a step may ask, which become a mark
on the step (`help`) instead of a box of their own.
"""

from typing import Literal

from pydantic import BaseModel, Field

from .workflow import State, Workflow

EXHAUSTED = "exhausted"


class HelpOut(BaseModel):
    state: str
    question: str


class NodeOut(BaseModel):
    state: str
    kind: Literal["agent", "action", "check", "human", "terminal"]
    employee: str | None = Field(description="Slug of who does it, for a step of a process")
    text: str = Field(description="The step's task, or the question a person answers")
    help: list[HelpOut] = Field(description="States where this step waits for a person and then goes on")


class EdgeOut(BaseModel):
    source: str
    target: str
    verdicts: list[str] = Field(
        description="The outcomes that lead there; `exhausted`: the target was entered its maximum number of times"
    )


class DiagramOut(BaseModel):
    """`nodes` are in reading order: an edge to an earlier one is a way back."""

    nodes: list[NodeOut]
    edges: list[EdgeOut]


def _ways(st: State, wf: Workflow) -> list[tuple[str, str]]:
    """(verdict, target) of every way out of the state, those of a step that may not be entered again included."""
    ways = list(st.next.items())
    for target in dict.fromkeys(st.next.values()):
        if wf.states[target].max_visits:
            ways.append((EXHAUSTED, wf.states[target].on_exhausted))
    return ways


def diagram(wf: Workflow) -> DiagramOut:
    ways = {name: _ways(st, wf) for name, st in wf.states.items()}
    stops = {name for name, st in wf.states.items() if st.terminal in ("failed", "cancelled")}

    helps: dict[str, list[str]] = {}  # step → the states where it waits for a person
    for name, st in wf.states.items():
        steps = {s for s, st2 in wf.states.items() if st2.kind == "agent" and name in _own(st2)}
        others = {s for s, st2 in wf.states.items() if name in st2.next.values()} - steps
        if st.human and len(steps) == 1 and not others and set(st.next.values()) <= steps | stops:
            helps.setdefault(steps.pop(), []).append(name)
    hidden = stops | {h for states in helps.values() for h in states}

    edges: dict[tuple[str, str], list[str]] = {}
    for name in wf.states.keys() - hidden:
        for verdict, target in ways[name]:
            if target != name and target not in hidden:
                verdicts = edges.setdefault((name, target), [])
                if verdict not in verdicts:
                    verdicts.append(verdict)

    order = _reading_order(wf.initial, {n: [t for v, t in ways[n] if (n, t) in edges] for n in wf.states})
    place = {name: i for i, name in enumerate(order)}
    return DiagramOut(
        nodes=[
            NodeOut(
                state=name,
                kind=st.kind,  # type: ignore[arg-type]  # one of workflow.KINDS
                employee=st.employee,
                text=(st.task or st.human or "").strip(),
                help=[HelpOut(state=h, question=wf.states[h].human or "") for h in helps.get(name, [])],
            )
            for name in order
            for st in [wf.states[name]]
        ],
        edges=[
            EdgeOut(source=s, target=t, verdicts=verdicts)
            for (s, t), verdicts in sorted(
                ((way, verdicts) for way, verdicts in edges.items() if way[0] in place),
                key=lambda e: (place[e[0][0]], place[e[0][1]]),
            )
        ],
    )


def _own(st: State) -> set[str]:
    """Where the step's own outcomes and its own limit of visits lead."""
    return set(st.next.values()) | ({st.on_exhausted} if st.max_visits else set())


def _reading_order(initial: str, targets: dict[str, list[str]]) -> list[str]:
    """What can be reached, each state after those that lead to it (ways back aside), the first way out first."""
    seen: set[str] = set()
    finished: list[str] = []

    def visit(name: str) -> None:
        seen.add(name)
        for target in reversed(targets[name]):
            if target not in seen:
                visit(target)
        finished.append(name)

    visit(initial)
    return finished[::-1]
