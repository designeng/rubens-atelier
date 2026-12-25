"""The diagram of a process: what is drawn, what is folded into a mark and what is left out."""

from app.config import settings
from app.diagram import diagram
from app.workflow import Workflow, load_workflows

ENDS = {"failed": {"terminal": "failed"}, "cancelled": {"terminal": "cancelled"}, "done": {"terminal": "succeeded"}}


def draw(**states):
    wf = {"name": "p", "employee": True, "initial": "a", "states": states | ENDS}
    d = diagram(Workflow.model_validate(wf))
    return [n.state for n in d.nodes], {(e.source, e.target): e.verdicts for e in d.edges}, d


def step(next, **more):
    return {"agent": "employee", "employee": "anna", "task": "Do it", "next": next, **more}


def ask(**next):
    return {"human": "?", "options": list(next), "next": next}


def test_the_shipped_process():
    d = diagram(load_workflows(settings.workflows_dir)["daily_deals"])
    assert [(n.state, n.kind, n.employee) for n in d.nodes] == [
        ("analyze", "agent", "anna"), ("assess", "agent", "igor"), ("propose", "agent", "anna"),
        ("accept", "human", None), ("done", "terminal", None),
    ]
    assert [[h.state for h in n.help] for n in d.nodes] == [["analyze_help"], ["assess_help"], ["propose_help"], [], []]
    assert [(e.source, e.target, e.verdicts) for e in d.edges] == [
        ("analyze", "assess", ["done"]),
        ("assess", "propose", ["done"]),
        ("propose", "accept", ["done"]),
        ("accept", "analyze", ["reanalyze"]),
        ("accept", "propose", ["rework"]),
        ("accept", "done", ["accept"]),
    ]


def test_a_question_two_steps_share_is_drawn():
    order, edges, d = draw(
        a=step({"done": "b", "error": "stuck"}), b=step({"done": "done", "error": "stuck"}),
        stuck=ask(again="a", abandon="cancelled"),
    )
    assert "stuck" in order and not any(n.help for n in d.nodes)
    assert edges["a", "stuck"] == edges["b", "stuck"] == ["error"]
    assert edges["stuck", "a"] == ["again"]


def test_a_question_that_leads_elsewhere_is_drawn():
    order, edges, _ = draw(
        a=step({"done": "done", "error": "q"}), q=ask(retry="a", skip="b"), b=step({"done": "done"}),
    )
    assert order == ["a", "q", "b", "done"]
    assert edges["q", "b"] == ["skip"]


def test_branches_follow_the_step_that_chooses_and_verdicts_are_joined():
    order, edges, _ = draw(
        a=step({"yes": "b", "maybe": "b", "no": "c"}, verdicts=["yes", "maybe", "no"]),
        c=step({"done": "done"}), b=step({"done": "done"}),
    )
    assert order == ["a", "b", "c", "done"]
    assert edges["a", "b"] == ["yes", "maybe"]


def test_a_limit_of_visits_that_leads_to_a_drawn_state_is_an_edge():
    _, edges, _ = draw(
        a=step({"done": "check"}), check=ask(ok="done", redo="b"),
        b=step({"done": "check"}, max_visits=2, on_exhausted="last"), last=ask(ok="done", stop="cancelled"),
    )
    assert edges["check", "last"] == ["exhausted"]


def test_unreachable_states_are_left_out():
    order, edges, _ = draw(a=step({"done": "done"}), b=step({"done": "a"}))
    assert order == ["a", "done"] and list(edges) == [("a", "done")]
