from datetime import timedelta

from app.config import settings
from app.db import Artifact, ItemEvent, utcnow
from app.reflection import DIGEST_LIMIT, EVIDENCE_LIMIT, corrections, digest
from app.workflow import load_workflows

STORY = load_workflows(settings.workflows_dir)["story"]


def history(*steps):
    """`steps`: (from_state, to_state, verdict, {artifact name: content written before the event})."""
    start, events, artifacts = utcnow(), [], []
    for n, (frm, to, verdict, written) in enumerate(steps):
        at = start + timedelta(seconds=2 * n + 1)
        artifacts += [Artifact(name=k, content=v, created_at=at - timedelta(seconds=1)) for k, v in written.items()]
        events.append(ItemEvent(from_state=frm, to_state=to, verdict=verdict, actor="worker:w1", at=at))
    return events, artifacts


STRAIGHT = [
    (None, "plan", None, {}),
    ("plan", "implement", "ready", {"planner": "plan"}),
    ("implement", "implement", "turn_limit", {"error": "out of turns"}),  # continues where it stopped
    ("implement", "sync_base", "done", {"implementer": "did it"}),
    ("sync_base", "resolve_conflicts", "conflict", {"sync_base": "conflicts in a.py"}),  # nobody's mistake
    ("resolve_conflicts", "sync_base", "done", {}),
    ("sync_base", "review", "done", {}),
    ("review", "publish", "approved", {"reviewer": "fine"}),
]


def test_a_story_that_went_straight_through_has_no_corrections():
    assert corrections(STORY, *history(*STRAIGHT)) == []


def test_reviewer_ci_and_people_sending_work_back_are_corrections():
    events, artifacts = history(
        (None, "plan", None, {}),
        ("plan", "clarify", "needs_clarification", {"planner": "which greeting?"}),
        ("clarify", "plan", "answered", {"human:clarify": "answered: say hi"}),
        ("plan", "implement", "ready", {}),
        ("implement", "sync_base", "done", {}),
        ("sync_base", "review", "done", {}),
        ("review", "implement", "changes_requested", {"reviewer": "add a newline", "harness_issues": "no uv"}),
        ("implement", "implement", "comment", {"human:comment:1": "use English"}),
        ("implement", "sync_base", "done", {}),
        ("sync_base", "review", "done", {}),
        ("review", "publish", "approved", {}),
        ("publish", "ci", "done", {}),
        ("ci", "implement", "failed", {"ci": "test: failure"}),
    )
    found = corrections(STORY, events, artifacts)
    assert [(c.event.from_state, c.event.verdict) for c in found] == [
        ("clarify", "answered"), ("review", "changes_requested"), ("implement", "comment"), ("ci", "failed"),
    ]
    evidence = [[a.name for a in c.evidence] for c in found]
    assert evidence == [["human:clarify"], ["reviewer"], ["human:comment:1"], ["ci"]]

    text = digest(found)
    assert text.startswith("Before it was merged, this story was corrected 4 times.")
    assert "### 2. review → implement (changes_requested, by worker:w1)" in text
    assert "### 3. A person's comments sent implement back to its session" in text
    assert '<evidence name="ci">\ntest: failure\n</evidence>' in text
    assert "no uv" not in text  # harness issues are for a person


def test_a_retry_after_escalation_is_a_correction():
    events, artifacts = history(
        (None, "plan", None, {}),
        ("plan", "implement", "ready", {}),
        ("implement", "needs_human", "verify_failed", {"error": "tests fail"}),
        ("needs_human", "implement", "retry", {}),
    )
    (found,) = corrections(STORY, events, artifacts)
    assert found.event.verdict == "retry" and found.evidence == []
    assert "(nothing was written down for it)" in digest([found])


def test_the_digest_keeps_both_ends_of_long_evidence_and_fits_the_prompt():
    log = "first problem " + "x" * 10_000 + " FAILED test_a"
    steps = [(None, "plan", None, {}), ("plan", "implement", "ready", {})]
    steps += [("ci", "implement", "failed", {"ci": log})] * 8
    text = digest(corrections(STORY, *history(*steps)))
    assert len(text) <= DIGEST_LIMIT and text.endswith("(the rest is left out for space)\n")
    evidence = text.split('<evidence name="ci">\n')[1].split("\n</evidence>")[0]
    assert evidence.startswith("first problem") and evidence.endswith("FAILED test_a")
    assert len(evidence) <= EVIDENCE_LIMIT + 3
