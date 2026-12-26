"""Actions: what virtual employees want changed outside the harness, a person's decision, the journal.

An agent's call of a tool with effect="write" runs nothing. `propose` stores it with its exact
arguments, a person approves or rejects it, and the harness runs it (toolbox.execute):

  pending ─ approve ─▶ approved ─▶ executing ─▶ done | failed | unknown ─ resolve ─▶ done | failed
     └─▶ rejected | expired | withdrawn  ◀─┘ (approved, but not begun in time or its task cancelled)

Nothing runs twice. Every change of status is a compare-and-set, and only the one who moves an
action from `approved` to `executing` calls the tool. Nothing ever leads back to `approved`: if the
process dies or the connection breaks in the middle, the action becomes `unknown` and a person finds
out what happened. A step that runs again and makes the same call gets the action already there.

What a person approves is what runs: `args` are never changed, and `digest`, which the approval has
to name, is checked again before the tool is called.

An action that was carried out has a receipt (EffectReceipt): what was changed outside, how we know,
and the digest of what was approved. It is written in the transaction that makes the action `done`, so
neither exists without the other. The outside system can't take part in that transaction. Between its
answer and our commit the action is `executing`; if we die there, `sweep` and the tool's `verify` find
the effect by the action's id. Receipts are only ever added, the database refuses to change them.

An action carries a list of what had been read before it was proposed (`sources`, see provenance.py). It
helps the person decide; it isn't part of what is approved, and refuses nothing.

News of an action goes where it was proposed, in the transaction that changes it: to a task as the
artifact `action:<short id>` (so the board and the agent's next prompt show it), to a chat as a
message. Whoever changes an action locks its task or conversation first, as the engine and the chat
do, so that the two never wait for each other.
"""

import hashlib
import json
import logging
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from . import provenance
from .config import settings
from .connectors import Effect
from .db import (
    Artifact,
    ChatMessage,
    Contact,
    Conversation,
    Database,
    EffectReceipt,
    Employee,
    EmployeeAction,
    Project,
    WorkItem,
    aware,
    utcnow,
)
from .models import ActionOrigin

log = logging.getLogger(__name__)

PENDING, APPROVED, EXECUTING = "pending", "approved", "executing"
DONE, FAILED, UNKNOWN = "done", "failed", "unknown"
REJECTED, EXPIRED, WITHDRAWN = "rejected", "expired", "withdrawn"
OPEN = (PENDING, APPROVED, EXECUTING, UNKNOWN)  # the same call again would risk doing it twice

# How we know of an effect: the outside system's answer, a later look at it, or a person's word.
Source = Literal["response", "lookup", "person"]

APPROVE, DENY = "approve", "deny"  # Employee.permissions
ARTIFACT_PREFIX = "action:"

MAX_ARGS = 12_000  # characters of JSON: a person has to read all of it
MAX_PENDING = 10  # per task or chat
BEGIN_WITHIN = timedelta(hours=1)  # an approval is not carried out long after it was given
TOOL_TIMEOUT_SECONDS = 30
LIMIT_WINDOW = timedelta(hours=24)  # for tools with a daily limit
STALE = timedelta(seconds=TOOL_TIMEOUT_SECONDS + 60)  # executing for longer: its process is gone
RECHECK = timedelta(minutes=2)  # an unknown outcome is looked up for this long, if the tool can
LOST = timedelta(seconds=15)  # approved for longer: whoever was to run it is gone
MIN_DIGEST = 16  # characters of the digest that an approval has to name
WRAP = 500  # characters of a value per line of a card
CHAT_SOURCES = 10  # sources of each kind named in a chat, the latest; the board has all of them
CHAT_RESULT = 1_500  # characters of a result shown in a chat; the journal has all of it

TEXTS = {
    "en": {
        "card": "Waiting for your approval: {name} #{short}",
        "until": "Not done yet. You can decide until {until} UTC.",
        "outside": "Read before this, may repeat outsiders' words:",
        "inside": "Read before this, the team's own:",
        "more": "and {count} more, see the board",
        "yes": "Do it", "no": "Reject", "was_done": "It was done", "was_not": "It was not done",
        DONE: "Done: {name} #{short}",
        FAILED: "Not done: {name} #{short}",
        UNKNOWN: (
            "Outcome unknown: {name} #{short}. The connection broke while it was being carried out. It will not "
            "be repeated: check whether it was done, then press a button."
        ),
        REJECTED: "Rejected, not done: {name} #{short}",
        EXPIRED: "Time is up, not done: {name} #{short}",
        WITHDRAWN: "Withdrawn, not done: {name} #{short}",
    },
    "ru": {
        "card": "Ждёт вашего подтверждения: {name} #{short}",
        "until": "Пока не выполнено. Решить можно до {until} UTC.",
        "outside": "Прочитано перед этим, там могут быть слова посторонних:",
        "inside": "Прочитано перед этим, из материалов команды:",
        "more": "и ещё {count}, все на доске",
        "yes": "Выполнить", "no": "Отклонить", "was_done": "Было выполнено", "was_not": "Не было выполнено",
        DONE: "Выполнено: {name} #{short}",
        FAILED: "Не выполнено: {name} #{short}",
        UNKNOWN: (
            "Исход неизвестен: {name} #{short}. Связь прервалась во время выполнения. Повтора не будет: проверьте, "
            "выполнено ли действие, и нажмите кнопку."
        ),
        REJECTED: "Отклонено, не выполнено: {name} #{short}",
        EXPIRED: "Срок истёк, не выполнено: {name} #{short}",
        WITHDRAWN: "Отозвано, не выполнено: {name} #{short}",
    },
}


class Refused(Exception):
    """The agent can't propose this. The text is for the agent."""


class DecisionError(Exception):
    """A decision that can't be taken. `key`: not_found | changed | decided | expired | forbidden."""

    def __init__(self, key: str, message: str):
        super().__init__(message)
        self.key = key


def digest_of(connector: str, tool: str, args: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([connector, tool, args], sort_keys=True).encode()).hexdigest()


def name_of(action: EmployeeAction) -> str:
    return f"{action.connector}.{action.tool}"


def short_id(action: EmployeeAction) -> str:
    return action.id[:8]


def permitted(employee: Employee, name: str) -> bool:
    """Whether the employee may propose the tool `<connector>.<tool>`."""
    return name.partition(".")[0] in employee.connectors and employee.permissions.get(name) == APPROVE


# Proposing


async def propose(
    db: Database, project: str, employee: str, origin: ActionOrigin, connector: str, tool: str, args: dict[str, Any]
) -> tuple[EmployeeAction, bool]:
    """The action for this call, and whether it is a new one. The caller has checked `args` against
    the tool's schema."""
    if len(json.dumps(args, ensure_ascii=False)) > MAX_ARGS:
        raise Refused(f"too long for a person to check: at most {MAX_ARGS} characters of arguments")
    digest = digest_of(connector, tool, args)
    place = f"item:{origin.item_id}" if origin.item_id else f"chat:{origin.conversation_id}"
    dedup_key = hashlib.sha256(f"{place}:{origin.step}:{digest}".encode()).hexdigest()
    here = _of(origin.item_id, origin.conversation_id)
    same = (
        select(EmployeeAction)
        .where(
            or_(
                EmployeeAction.dedup_key == dedup_key,
                here & (EmployeeAction.digest == digest) & EmployeeAction.status.in_(OPEN),
            )
        )
        .order_by(EmployeeAction.created_at.desc())
        .limit(1)
    )
    async with db.session() as s:
        who = await s.scalar(
            select(Employee)
            .join(Project, Project.id == Employee.project_id)
            .where(Project.slug == project, Employee.slug == employee)
        )
        if who is None or not permitted(who, f"{connector}.{tool}"):
            raise Refused("you are not allowed to propose this")
        # Locked: an action must not slip in behind the task's cancellation.
        if origin.item_id:
            item = await s.get(WorkItem, origin.item_id, with_for_update=True)
            current = item is not None and item.version == origin.step and item.employee_id == who.id
        else:
            conversation = await s.get(Conversation, origin.conversation_id, with_for_update=True)
            current = conversation is not None and conversation.active and conversation.employee_id == who.id
        if not current:
            raise Refused("this task is no longer yours to work on")
        if existing := await s.scalar(same):
            return existing, False
        waiting = await s.scalar(
            select(func.count()).select_from(EmployeeAction).where(here, EmployeeAction.status == PENDING)
        )
        if waiting and waiting >= MAX_PENDING:
            raise Refused(f"{waiting} actions already wait for a decision here; propose no more until they are decided")
        now = utcnow()
        action = EmployeeAction(
            project_id=who.project_id, employee_id=who.id, item_id=origin.item_id,
            conversation_id=origin.conversation_id, step=origin.step, connector=connector, tool=tool, args=args,
            digest=digest, dedup_key=dedup_key, status=PENDING, created_at=now,
            sources=await provenance.before(s, origin),
            expires_at=now + timedelta(hours=settings.action_ttl_hours),
        )
        s.add(action)
        try:
            await s.flush()
        except IntegrityError:
            await s.rollback()
            return (await s.scalars(same)).one(), False
        if action.item_id:  # a chat shows it once the turn is over (ChatService._finish)
            await _announce(s, action)
        await s.commit()
    log.info("action %s proposed: %s by %s/%s", action.id, name_of(action), project, employee)
    return action, True


async def withdraw(
    s: AsyncSession,
    *where: ColumnElement[bool],
    reason: str,
    statuses: Sequence[str] = (PENDING,),
) -> int:
    """Take back actions nobody has begun to carry out. The caller holds their task or conversation
    locked, and commits."""
    actions = await s.scalars(select(EmployeeAction).where(*where, EmployeeAction.status.in_(statuses)))
    count = 0
    for action in list(actions):
        # Without its key, so that the agent may propose the same again.
        if await _move(s, action, statuses, status=WITHDRAWN, comment=reason, dedup_key=None, finished_at=utcnow()):
            await _announce(s, action)
            count += 1
    return count


async def withdraw_own(db: Database, project: str, employee: str, origin: ActionOrigin, ref: str) -> EmployeeAction:
    """The agent takes back a proposal of its own in its task or chat; `ref` is the id or its beginning."""
    ref = ref.strip().lstrip("#")
    async with db.session() as s:
        here = _of(origin.item_id, origin.conversation_id) & EmployeeAction.employee_id.in_(
            select(Employee.id)
            .join(Project, Project.id == Employee.project_id)
            .where(Project.slug == project, Employee.slug == employee)
        )
        matching = EmployeeAction.id.startswith(ref, autoescape=True)
        rows = list(await s.scalars(select(EmployeeAction).where(here, matching)))
        if len(ref) < 8 or len(rows) != 1:
            raise Refused(f"no action {ref[:40]!r} of yours here")
        action = await _locked(s, rows[0].id)
        reason = "the employee took it back"
        if not await withdraw(s, EmployeeAction.id == action.id, reason=reason):
            raise Refused(f"too late, its status is {action.status}")
        await s.commit()
    return action


# Deciding


async def approve(db: Database, action_id: str, digest: str, by: str) -> EmployeeAction:
    """`digest` is of what the person saw, or its first MIN_DIGEST characters or more."""
    async with db.session() as s:
        action = await _locked(s, action_id)
        now = utcnow()
        if action.status == PENDING and aware(action.expires_at) <= now:
            await _expire(s, action)
            await s.commit()
        if action.status != PENDING:
            raise _decided(action)
        actual = digest_of(action.connector, action.tool, action.args)
        if len(digest) < MIN_DIGEST or not actual.startswith(digest) or action.digest != actual:
            raise DecisionError("changed", "the digest is not of this action: look at it again before approving")
        if not permitted(await s.get_one(Employee, action.employee_id), name_of(action)):
            raise DecisionError("forbidden", f"the employee is no longer allowed to use {name_of(action)}")
        moved = await _move(
            s, action, (PENDING,), status=APPROVED, decided_by=by, decided_at=now, expires_at=now + BEGIN_WITHIN
        )
        if not moved:
            raise _decided(action)
        await s.commit()
    log.info("action %s approved by %s", action.id, by)
    return action


async def reject(db: Database, action_id: str, by: str, comment: str = "") -> EmployeeAction:
    async with db.session() as s:
        action = await _locked(s, action_id)
        now = utcnow()
        values = {"decided_by": by, "decided_at": now, "finished_at": now, "comment": comment.strip() or None}
        if not await _move(s, action, (PENDING,), status=REJECTED, **values):
            raise _decided(action)
        await _announce(s, action)
        await s.commit()
    log.info("action %s rejected by %s", action.id, by)
    return action


async def resolve(
    db: Database, action_id: str, outcome: Literal["done", "failed"], by: str, comment: str = ""
) -> EmployeeAction:
    """A person found out what became of an `unknown` action."""
    async with db.session() as s:
        action = await _locked(s, action_id)
        values: dict[str, Any] = {"resolved_by": by, "resolved_at": utcnow()}
        if comment.strip():
            values["result"] = comment.strip()
        if not await _move(s, action, (UNKNOWN,), status=outcome, **values):
            raise DecisionError("decided", f"the outcome is not in question, the action's status is {action.status}")
        if outcome == DONE:
            await _receipt(s, action, Effect(comment.strip()), "person", by)
        await _announce(s, action)
        await s.commit()
    log.info("action %s: %s says it was %s", action.id, by, outcome)
    return action


def _decided(action: EmployeeAction) -> DecisionError:
    if action.status == EXPIRED:
        return DecisionError("expired", "the action has expired")
    return DecisionError("decided", f"the action no longer waits for a decision, its status is {action.status}")


# Carrying out (called by toolbox.execute)


async def begin(
    db: Database, action_id: str, refusal: str | None, limit: Callable[[str, Employee], int | None] | None = None,
    shares_limit: tuple[str, ...] = (),
) -> tuple[EmployeeAction, str, Employee] | None:
    """Claim an approved action: from here on it is this caller's to run, once. Returns it with the
    slug of its project and with its employee. None: it isn't to be run (any more).
    `refusal`: why this process can't run it; it fails then, as it does if it may not run any more.
    `limit`: how many of its kind the employee may have carried out in a day, given the project's slug;
    `shares_limit`: other tools of the connector that are of its kind."""
    async with db.session() as s:
        action = await _locked(s, action_id)
        if action.status != APPROVED:
            return None
        if aware(action.expires_at) <= utcnow():
            await _expire(s, action)
            await s.commit()
            return None
        # Locked, so that two actions can't both take the last place under a daily limit.
        employee = await s.get_one(Employee, action.employee_id, with_for_update={"key_share": True})
        project = await s.get_one(Project, action.project_id)
        if not permitted(employee, name_of(action)):
            refusal = "the employee is no longer allowed to use this tool"
        elif digest_of(action.connector, action.tool, action.args) != action.digest:
            refusal = "the arguments are not the ones that were approved"
        if not refusal and limit and (most := limit(project.slug, employee)) is not None:
            if await _carried_out(s, action, shares_limit) >= most:
                refusal = f"nothing was done: the limit of {most} in 24 hours for {name_of(action)} is reached"
        if refusal:
            if await _move(s, action, (APPROVED,), status=FAILED, result=refusal, finished_at=utcnow()):
                await _announce(s, action)
        elif not await _move(s, action, (APPROVED,), status=EXECUTING, started_at=utcnow()):
            return None
        await s.commit()
    if refusal:
        log.error("action %s not carried out: %s", action.id, refusal)
        return None
    return action, project.slug, employee


async def _carried_out(s: AsyncSession, action: EmployeeAction, shares_limit: tuple[str, ...]) -> int:
    """How many of the same kind the employee has had carried out lately, or may have."""
    query = select(func.count()).select_from(EmployeeAction).where(
        EmployeeAction.employee_id == action.employee_id,
        EmployeeAction.connector == action.connector,
        EmployeeAction.tool.in_((action.tool, *shares_limit)),
        EmployeeAction.status.in_((EXECUTING, DONE, UNKNOWN)),
        EmployeeAction.started_at > utcnow() - LIMIT_WINDOW,
    )
    return await s.scalar(query) or 0


async def finish(
    db: Database, action_id: str, status: str, result: str | Effect, source: Source = "response"
) -> None:
    """What came of it. Also accepted after `sweep` has given the action up, unless a person has
    said by then what happened: their word stays, but the receipt is kept beside it."""
    effect = result if isinstance(result, Effect) else Effect(result)
    async with db.session() as s:
        action = await _locked(s, action_id)
        was = action.status
        values = {"status": status, "result": effect.text.replace("\0", ""), "finished_at": utcnow()}
        moved = await _move(s, action, (EXECUTING, UNKNOWN), **values)
        if moved and not (was == status == UNKNOWN):
            await _announce(s, action)
        if status == DONE:
            await _receipt(s, action, effect, source)
            if not moved and action.status != DONE:
                log.warning("action %s: carried out after all, but its status is already %s", action_id, action.status)
        await s.commit()
    log.log(logging.WARNING if status == UNKNOWN else logging.INFO, "action %s: %s", action_id, status)


async def _receipt(
    s: AsyncSession, action: EmployeeAction, effect: Effect, source: Source, by: str | None = None
) -> None:
    """Add the receipt, one per source. The caller holds the action locked, and commits."""
    known = select(EffectReceipt.id).where(EffectReceipt.action_id == action.id, EffectReceipt.source == source)
    if await s.scalar(known):
        return
    s.add(
        EffectReceipt(
            action_id=action.id, digest=action.digest, source=source, by=by, exact=effect.exact,
            ref=effect.ref.replace("\0", "") or None, version=effect.version.replace("\0", "") or None,
            text=effect.text.replace("\0", ""),
        )
    )


async def receipts(s: AsyncSession, action_ids: Iterable[str]) -> dict[str, list[EffectReceipt]]:
    """The receipts of the actions that have any, oldest first."""
    found: dict[str, list[EffectReceipt]] = {}
    query = select(EffectReceipt).where(EffectReceipt.action_id.in_(list(action_ids)))
    for receipt in await s.scalars(query.order_by(EffectReceipt.observed_at)):
        found.setdefault(receipt.action_id, []).append(receipt)
    return found


async def sweep(db: Database) -> list[str]:
    """Expire what nobody decided in time and give up what died half-way. Returns the approved
    actions whose execution got lost before it began: it is safe to run those."""
    now = utcnow()
    overdue = EmployeeAction.status.in_((PENDING, APPROVED)) & (EmployeeAction.expires_at <= now)
    dead = (EmployeeAction.status == EXECUTING) & (EmployeeAction.started_at < now - STALE)
    lost = (EmployeeAction.status == APPROVED) & (EmployeeAction.decided_at < now - LOST)
    async with db.session() as s:
        ids = list(await s.scalars(select(EmployeeAction.id).where(overdue | dead)))
    for action_id in ids:
        async with db.session() as s:
            action = await _locked(s, action_id)
            if action.status == EXECUTING:
                why = "the process carrying it out stopped"
                if await _move(s, action, (EXECUTING,), status=UNKNOWN, result=why, finished_at=now):
                    log.warning("action %s: outcome unknown, %s", action.id, why)
                    await _announce(s, action)
            else:
                await _expire(s, action)
            await s.commit()
    async with db.session() as s:
        return list(await s.scalars(select(EmployeeAction.id).where(lost)))


async def uncertain(db: Database) -> list[str]:
    """Actions whose outcome became unknown just now: worth looking it up."""
    fresh = (EmployeeAction.status == UNKNOWN) & (EmployeeAction.finished_at > utcnow() - RECHECK)
    async with db.session() as s:
        return list(await s.scalars(select(EmployeeAction.id).where(fresh)))


async def _expire(s: AsyncSession, action: EmployeeAction) -> None:
    now = utcnow()
    if await _move(
        s, action, (PENDING, APPROVED), EmployeeAction.expires_at <= now, status=EXPIRED, finished_at=now
    ):
        await _announce(s, action)


# Changing a row


def _of(item_id: str | None, conversation_id: str | None) -> ColumnElement[bool]:
    if item_id:
        return EmployeeAction.item_id == item_id
    return EmployeeAction.conversation_id == conversation_id


async def _locked(s: AsyncSession, action_id: str) -> EmployeeAction:
    """The action as it is now, with its task or conversation locked."""
    action = await s.get(EmployeeAction, action_id)
    if action is None:
        raise DecisionError("not_found", "action not found")
    if action.item_id:
        await s.scalar(select(WorkItem.id).where(WorkItem.id == action.item_id).with_for_update())
    else:
        await s.scalar(select(Conversation.id).where(Conversation.id == action.conversation_id).with_for_update())
    await s.refresh(action)
    return action


async def _move(
    s: AsyncSession, action: EmployeeAction, statuses: Iterable[str], *where: ColumnElement[bool], **values: Any
) -> bool:
    """Change the action if its status is still one of `statuses`. `action` is up to date afterwards."""
    res = await s.execute(
        update(EmployeeAction)
        .where(EmployeeAction.id == action.id, EmployeeAction.status.in_(tuple(statuses)), *where)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await s.refresh(action)
    return res.rowcount == 1  # type: ignore[attr-defined]


# Telling


async def _announce(s: AsyncSession, action: EmployeeAction) -> None:
    if action.item_id:
        by = (await s.get_one(Employee, action.employee_id)).name
        name = f"{ARTIFACT_PREFIX}{short_id(action)}"
        s.add(Artifact(item_id=action.item_id, name=name, content=record(action, by)))
    elif action.conversation_id and not (action.status == WITHDRAWN and action.seen_status is None):
        # (One withdrawn before its card was shown is no news to the person.)
        conversation = await s.get_one(Conversation, action.conversation_id)
        contact = await s.get_one(Contact, conversation.contact_id)
        now = utcnow()
        s.add(
            ChatMessage(
                conversation_id=conversation.id, direction="out", text=outcome(action, contact.language),
                action_id=action.id, buttons=action.status == UNKNOWN, next_attempt_at=now, created_at=now,
            )
        )


def say(language: str, key: str, **values: str) -> str:
    return TEXTS["ru" if language.lower().startswith("ru") else "en"][key].format(**values)


def card(action: EmployeeAction, language: str) -> list[str]:
    """What will happen, in full, as lines."""
    return [
        say(language, "card", name=name_of(action), short=short_id(action)),
        "",
        *describe(action.args),
        "",
        *_sources(action, language),
        say(language, "until", until=_until(action)),
    ]


def _sources(action: EmployeeAction, language: str) -> list[str]:
    lines = []
    for key, outside in (("outside", True), ("inside", False)):
        if found := [s for s in action.sources or [] if s["outside"] == outside]:
            lines.append(say(language, key))
            if (left := len(found) - CHAT_SOURCES) > 0:
                lines.append(f"• {say(language, 'more', count=str(left))}")
            lines += [f"• {s['tool']}: {visible(s['title'])}" for s in found[-CHAT_SOURCES:]]
            lines.append("")
    return lines


def outcome(action: EmployeeAction, language: str) -> str:
    text = say(language, action.status, name=name_of(action), short=short_id(action))
    details = [action.result, action.comment]
    if action.status == UNKNOWN:  # the text says it already, in the person's language
        details = []
    return "\n".join([text, *(_clip(visible(d), CHAT_RESULT) for d in details if d)])


def record(action: EmployeeAction, by: str = "") -> str:
    """The action for a task's page and its agents. `by`: the name of the employee who proposed it."""
    status = {
        PENDING: f"pending: not done, waits for a person's approval until {_until(action)} UTC",
        FAILED: "failed: not done",
        UNKNOWN: "unknown: it may or may not have been done. It is not repeated; a person has to check",
    }.get(action.status, action.status if action.status == DONE else f"{action.status}: not done")
    lines = [f"Status: {status}", f"Action: {name_of(action)}, id {action.id}", f"Digest: {action.digest}"]
    if by:
        lines.append(f"Proposed by: {by}")
    if action.decided_by:
        lines.append(f"Decided by: {action.decided_by}")
    if action.resolved_by:
        lines.append(f"Outcome confirmed by: {action.resolved_by}")
    for label, text in (("Comment", action.comment), ("Result", action.result)):
        if text:
            lines.append(f"{label}: {text}")
    return "\n".join([*lines, "", "Arguments:", *describe(action.args)])


async def report(
    s: AsyncSession, *, item_id: str | None = None, conversation_id: str | None = None, employee_id: str | None = None
) -> list[EmployeeAction]:
    """The actions whose status the agent has to know before it goes on: those that wait
    for a decision and, in a chat, those whose status it hasn't been told. In a task: the latest.
    `employee_id`: only this employee's, as a task may be the work of several."""
    query = select(EmployeeAction).where(_of(item_id, conversation_id))
    if employee_id:
        query = query.where(EmployeeAction.employee_id == employee_id)
    if conversation_id:
        news = EmployeeAction.seen_status.is_distinct_from(EmployeeAction.status)
        query = query.where(news | (EmployeeAction.status == PENDING))
    rows = await s.scalars(query.order_by(EmployeeAction.created_at.desc()).limit(MAX_PENDING * 2))
    return list(reversed(list(rows)))


def report_prompt(actions: Sequence[EmployeeAction]) -> str:
    if not actions:
        return ""
    return "\n<your_actions>\n{}\n</your_actions>\n".format("\n\n".join(record(a) for a in actions))


def describe(args: dict[str, Any]) -> list[str]:
    """The arguments for a person to check, all of them. A value of several lines is set off with
    a bar, so that a line of a letter can't pass for another argument."""
    lines = []
    for key, text in shown(args):
        if "\n" not in text and len(text) <= WRAP:
            lines.append(f"{key}: {text}")
            continue
        lines.append(f"{key}:")
        for line in text.split("\n"):
            lines.append(f"│ {line[:WRAP]}")
            lines += [f"┆ {line[i : i + WRAP]}" for i in range(WRAP, len(line), WRAP)]  # the same line, continued
    return lines


def shown(args: dict[str, Any]) -> list[tuple[str, str]]:
    """Names and values as a person may read them."""
    return [
        (
            visible(key).replace("\n", "\\n"),
            visible(value if isinstance(value, str) and value else json.dumps(value, ensure_ascii=False)),
        )
        for key, value in args.items()
    ]


def visible(text: str) -> str:
    """Characters that show nothing or reorder what is shown are spelled out."""
    return "".join(
        c if c in "\n\t\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
        else f"\\u{ord(c):04x}"
        for c in text
    )


def _until(action: EmployeeAction) -> str:
    return f"{aware(action.expires_at):%Y-%m-%d %H:%M}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…"


