"""Reflection: what a merged story's corrections teach the project's later agents.

A story that went straight through teaches little that the planner and reviewer haven't proposed
already. One that was sent back, by the reviewer, by CI or by a person, holds the lessons worth
keeping: what the first attempt got wrong, and what the correction said. The `reflect` action
finds those corrections in the item's history and, only when there are some, writes them up as
the `reflect` artifact for the reflector role, which proposes notes from them (see `memory`).
Grounding the reflection in real corrections keeps it from spending tokens on guesses.

A correction is an event that
- sends the item back to an agent state it was in before, from an agent, check, human or terminal
  state (review → implement, ci → implement, a person's retry, replan, rework or reopen), or
- has the role read a person's comments (`engine.COMMENT`).
Action states are left out: a merge conflict (sync_base → resolve_conflicts) is nobody's mistake,
and neither is a step that runs again where it stopped (implement → implement out of turns).
"""

from dataclasses import dataclass, field

from .db import Artifact, ItemEvent
from .engine import COMMENT
from .workflow import Workflow

CORRECTED = "corrected"
EVIDENCE_LIMIT = 3_000  # per artifact: the gist of a review or a CI log, not all of it
DIGEST_LIMIT = 11_000  # below steps.ARTIFACT_LIMIT, so the prompt keeps the digest whole
# Artifacts never put into an agent's prompt: steps.HARNESS_ISSUES (for a person) and
# checks.CI_RERUN (the ci check's own bookkeeping).
HIDDEN = {"harness_issues", "ci_rerun"}


@dataclass
class Correction:
    event: ItemEvent
    evidence: list[Artifact] = field(default_factory=list)  # what was produced since the previous event


def corrections(wf: Workflow, events: list[ItemEvent], artifacts: list[Artifact]) -> list[Correction]:
    """The item's corrections, oldest first, each with the artifacts that explain it. `events` and
    `artifacts` are the item's whole history in order."""
    found, entered, since = [], set(), None
    for ev in events:
        if _is_correction(wf, ev, entered):
            evidence = [
                a
                for a in artifacts
                if (since is None or a.created_at > since) and a.created_at <= ev.at and a.name not in HIDDEN
            ]
            found.append(Correction(ev, evidence))
        entered.add(ev.to_state)
        since = ev.at
    return found


def _is_correction(wf: Workflow, ev: ItemEvent, entered: set[str]) -> bool:
    if ev.verdict == COMMENT:
        return True
    target = wf.states.get(ev.to_state)
    origin = wf.states.get(ev.from_state) if ev.from_state else None
    return bool(
        target
        and target.agent
        and origin
        and not origin.action
        and ev.to_state != ev.from_state
        and ev.to_state in entered
    )


def digest(found: list[Correction]) -> str:
    """The corrections as Markdown for the reflector, within DIGEST_LIMIT."""
    parts = [
        f"Before it was merged, this story was corrected {len(found)} time{'s' if len(found) != 1 else ''}. "
        "Each correction names the step that sent the work back and what was said there.\n"
    ]
    for n, c in enumerate(found, 1):
        ev = c.event
        if ev.verdict == COMMENT:
            head = f"### {n}. A person's comments sent {ev.to_state} back to its session"
        else:
            head = f"### {n}. {ev.from_state} → {ev.to_state} ({ev.verdict or 'no verdict'}, by {ev.actor})"
        body = "".join(
            f'\n<evidence name="{a.name}">\n{_clip(a.content)}\n</evidence>\n' for a in c.evidence
        ) or "\n(nothing was written down for it)\n"
        parts.append(f"\n{head}\n{body}")
    text = "".join(parts)
    if len(text) > DIGEST_LIMIT:
        text = text[: DIGEST_LIMIT - 60].rstrip() + "\n\n(the rest is left out for space)\n"
    return text


def _clip(content: str) -> str:
    content = content.strip()
    if len(content) <= EVIDENCE_LIMIT:
        return content
    # Both ends: a review leads with its worst problem, a CI log ends with the failure.
    head = EVIDENCE_LIMIT // 3
    return f"{content[:head]}\n…\n{content[-(EVIDENCE_LIMIT - head):]}"
