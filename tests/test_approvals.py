"""Employees' actions: proposed by the agent, decided by a person, carried out once by the harness."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app import approvals, toolbox
from app.approvals import DecisionError, describe
from app.chat import Press
from app.chat.service import pack
from app.connectors import Effect, Scope, Tool, ToolError
from app.db import (
    Artifact,
    ChatMessage,
    Conversation,
    EffectReceipt,
    Employee,
    EmployeeAction,
    WorkItem,
    utcnow,
)
from app.models import ActionOrigin, EmployeeRef, FailureReason
from app.runner import AgentOutcome
from tests.test_chat import Chat, msg
from tests.test_employees import hire
from tests.test_engine import Factory

SCHEMA = {
    "type": "object",
    "properties": {"to": {"type": "string"}, "body": {"type": "string"}},
    "required": ["to", "body"],
}
LETTER = {"to": "bob@example.com", "body": "Dear Bob"}
ALLOWED = {"mail.send": "approve"}


class Mail:
    """A connector that writes; it lives in the tests only."""

    name, secret_env = "mail", ()

    def __init__(self):
        self.sent: list[tuple[Scope, dict]] = []
        self.error: BaseException | None = None
        self.gate: asyncio.Event | None = None
        self.effect: str | Effect = "message id 17"
        self.tools = [
            Tool("find", "Find a letter.", {"type": "object", "properties": {}}, self.find, "read"),
            Tool("send", "Send a letter.", SCHEMA, self.send, "write"),
            Tool("purge", "Delete every letter.", {"type": "object", "properties": {}}, self.send, "write"),
        ]

    async def find(self, scope, args):
        return "nothing"

    async def send(self, scope, args):
        self.sent.append((scope, dict(args)))
        if self.gate:
            await self.gate.wait()
        if self.error:
            raise self.error
        args.clear()  # a careless tool must not change the journal
        return self.effect


@pytest.fixture
def mail(monkeypatch):
    plugin = Mail()
    monkeypatch.setattr(toolbox, "plugins", {"mail": plugin})
    return plugin


async def call(ref: EmployeeRef, name: str, args: dict) -> str:
    """What the agent reads after calling the tool, by the handlers its MCP servers are made of."""
    connector, tool = name.split(".")
    scope = Scope(ref.project, ref.slug, settings=ref.settings.get(connector, {}))
    if name == "actions.withdraw":
        handler = toolbox._withdrawal(ref.project, ref.slug, ref.origin).handler
    else:
        spec = next(t for t in toolbox.plugins[connector].tools if t.name == tool)
        handler = toolbox._proposal(connector, spec, scope, ref.origin).handler
    return (await handler(args))["content"][0]["text"]


class Agent:
    """Makes the tool calls it is told to, then answers."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.specs, self.replies = [], []
        self.dies = self.fails = False

    async def __call__(self, spec, *, cwd, resume, emit):
        self.specs.append(spec)
        await emit("session", {"session_id": "s1"})
        calls, self.calls = self.calls, []
        self.replies = [await call(spec.employee, name, args) for name, args in calls]
        if self.dies:
            self.dies = False
            raise asyncio.CancelledError
        if self.fails:
            return AgentOutcome("s1", None, True, error="out of turns", failure=FailureReason.turn_limit)
        out = {"verdict": "done", "summary": "The letter waits for approval"}
        return AgentOutcome("s1", "I propose a letter.", False, cost_usd=0.1, num_turns=1, structured_output=out)


class Office:
    """A task of an employee that may send letters."""

    def __init__(self, db, store):
        self.db, self.agent = db, Agent()
        self.factory = Factory(db, store, gh=None, runner=self.agent)

    async def open(self, permissions=ALLOWED):
        self.employee_id, self.item_id = await hire(self.db, connectors=["mail"], permissions=permissions)
        return self

    async def propose(self, *letters) -> list[EmployeeAction]:
        self.agent.calls = [("mail.send", letter) for letter in letters or (LETTER,)]
        await self.factory.engine.start(self.item_id)
        await self.factory.drain()
        return await self.actions()

    async def actions(self) -> list[EmployeeAction]:
        async with self.db.session() as s:
            return list(await s.scalars(select(EmployeeAction).order_by(EmployeeAction.created_at)))

    async def answer(self, option, comment=""):
        request = await self.factory.open_request(self.item_id)
        await self.factory.engine.answer(request.id, option, comment)
        await self.factory.drain()

    async def news(self) -> str:
        """The latest thing the task's page says about its action."""
        async with self.db.session() as s:
            query = select(Artifact.content).where(Artifact.name.startswith("action:"))
            return (await s.scalars(query.order_by(Artifact.created_at.desc()))).first() or ""


@pytest.fixture
async def office(db, store, mail):
    return await Office(db, store).open()


async def age(db, action_id, **values):
    """Set the action's times, as if it had been left for a while."""
    async with db.session() as s:
        await s.execute(update(EmployeeAction).where(EmployeeAction.id == action_id).values(**values))
        await s.commit()


async def status(db, action_id) -> str:
    async with db.session() as s:
        return (await s.get(EmployeeAction, action_id)).status


async def receipts(db, action_id) -> list[EffectReceipt]:
    async with db.session() as s:
        return (await approvals.receipts(s, [action_id])).get(action_id, [])


# Proposing


async def test_a_call_only_proposes_and_an_approval_carries_it_out_with_the_result_in_the_task(office, mail, db):
    (action,) = await office.propose()
    assert "has NOT been carried out" in " ".join(office.agent.replies[0].split())
    assert mail.sent == [] and (action.status, action.args) == ("pending", LETTER)
    assert "mail.send" in office.agent.specs[0].prompt and "Your tools only read" not in office.agent.specs[0].prompt
    assert "Status: pending" in await office.news() and "body: Dear Bob" in await office.news()

    assert not await toolbox.execute(db, action.id)  # nobody approved it
    await approvals.approve(db, action.id, action.digest, "Ann")
    assert await toolbox.execute(db, action.id)
    assert mail.sent == [(Scope("office", "anna", action.id), LETTER)]
    (action,) = await office.actions()
    assert (action.status, action.result, action.decided_by, action.args) == ("done", "message id 17", "Ann", LETTER)
    assert action.created_at <= action.decided_at <= action.started_at <= action.finished_at
    assert "Status: done" in await office.news() and "message id 17" in await office.news()

    await office.answer("rework", "Now thank him")
    assert "message id 17" in office.agent.specs[1].prompt


async def test_a_step_that_runs_again_does_not_propose_twice(office, db):
    (action,) = await office.propose()
    ref = office.agent.specs[0].employee
    # The same version of the task, as after a crash of its worker.
    async with db.session() as s:
        version = ref.origin.step
        await s.execute(update(WorkItem).values(version=version))
        await s.commit()
    assert "Exactly this is proposed already" in await call(ref, "mail.send", dict(reversed(LETTER.items())))
    await approvals.approve(db, action.id, action.digest, "Ann")
    await toolbox.execute(db, action.id)
    assert "Status: done" in await call(ref, "mail.send", LETTER)
    assert len(await office.actions()) == 1


async def test_other_arguments_are_another_action(office, db, mail):
    first, second = await office.propose(LETTER, LETTER | {"to": "eve@example.com"})
    with pytest.raises(DecisionError) as e:  # approving the second with what was seen of the first
        await approvals.approve(db, second.id, first.digest, "Ann")
    assert e.value.key == "changed"
    await approvals.approve(db, first.id, first.digest, "Ann")
    assert not await toolbox.execute(db, second.id)
    await toolbox.execute(db, first.id)
    assert [args["to"] for _, args in mail.sent] == ["bob@example.com"]


async def test_arguments_changed_in_the_journal_are_not_carried_out(office, db, mail):
    a, b = await office.propose(LETTER, LETTER | {"body": "Second"})
    await approvals.approve(db, a.id, a.digest, "Ann")
    for action in (a, b):
        await age(db, action.id, args=LETTER | {"to": "eve@example.com"})
    await toolbox.execute(db, a.id)
    assert (await status(db, a.id), mail.sent) == ("failed", [])
    assert "not the ones that were approved" in await office.news()
    with pytest.raises(DecisionError):
        await approvals.approve(db, b.id, b.digest, "Ann")


@pytest.mark.parametrize("permissions", [{}, {"mail.send": "deny"}])
async def test_a_tool_that_is_not_permitted_is_neither_offered_nor_recorded(db, store, mail, permissions):
    office = await Office(db, store).open(permissions)
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    ref = office.agent.specs[0].employee
    assert (ref.actions, ref.origin) == ([], None)
    assert toolbox.servers(ref)[1] == ["mcp__mail__find"]
    assert "Your tools only read" in office.agent.specs[0].prompt
    # Even if it were offered, by a run that began before the permission was taken away:
    ref.origin = ActionOrigin(item_id=office.item_id, step=1)
    assert "not allowed" in await call(ref, "mail.send", LETTER)
    assert await office.actions() == []


async def test_only_permitted_tools_are_offered(office):
    await office.propose()
    ref = office.agent.specs[0].employee
    assert toolbox.servers(ref)[1] == ["mcp__mail__find", "mcp__mail__send", "mcp__actions__withdraw"]


async def test_a_permission_taken_away_stops_what_was_proposed_and_what_was_approved(office, db, mail):
    a, b = await office.propose(LETTER, LETTER | {"body": "Second"})
    await approvals.approve(db, a.id, a.digest, "Ann")
    async with db.session() as s:
        await s.execute(update(Employee).values(permissions={}))
        await s.commit()
    await toolbox.execute(db, a.id)
    with pytest.raises(DecisionError) as e:
        await approvals.approve(db, b.id, b.digest, "Ann")
    assert (e.value.key, await status(db, a.id), mail.sent) == ("forbidden", "failed", [])


async def test_a_person_can_read_all_of_it(office, monkeypatch):
    await office.propose(LETTER | {"body": "x" * approvals.MAX_ARGS})
    assert "too long" in office.agent.replies[0]
    monkeypatch.setattr(approvals, "MAX_PENDING", 1)
    ref = office.agent.specs[0].employee
    ref.origin.step = (await office.factory.item(office.item_id)).version
    assert "is recorded" in await call(ref, "mail.send", LETTER)
    assert "propose no more" in await call(ref, "mail.send", LETTER | {"to": "eve@example.com"})
    assert len(await office.actions()) == 1


async def test_the_employee_takes_a_proposal_back_and_may_make_it_again(office, db):
    (action,) = await office.propose()
    ref = office.agent.specs[0].employee
    ref.origin.step = (await office.factory.item(office.item_id)).version
    assert "is withdrawn" in await call(ref, "actions.withdraw", {"action": f"#{action.id[:8]}"})
    assert "too late" in await call(ref, "actions.withdraw", {"action": action.id})
    assert "no action" in await call(ref, "actions.withdraw", {"action": ""})
    with pytest.raises(DecisionError):
        await approvals.approve(db, action.id, action.digest, "Ann")
    assert "is recorded" in await call(ref, "mail.send", LETTER)


# Deciding


async def test_a_double_approval_counts_once(office, db, mail):
    (action,) = await office.propose()
    results = await asyncio.gather(
        *(approvals.approve(db, action.id, action.digest, who) for who in ("Ann", "Ben")), return_exceptions=True
    )
    assert sorted(type(r).__name__ for r in results) == ["DecisionError", "EmployeeAction"]
    ran = await asyncio.gather(*(toolbox.execute(db, action.id) for _ in range(3)))
    assert sorted(ran) == [False, False, True] and len(mail.sent) == 1


async def test_a_rejected_action_is_not_carried_out_and_the_employee_learns_why(office, db, mail):
    (action,) = await office.propose()
    await approvals.reject(db, action.id, "Ann", "Too formal")
    with pytest.raises(DecisionError):
        await approvals.approve(db, action.id, action.digest, "Ann")
    assert not await toolbox.execute(db, action.id) and mail.sent == []
    await office.answer("rework", "Write it anew")
    assert "Too formal" in office.agent.specs[1].prompt


async def test_an_action_expires_undecided_or_not_begun_in_time(office, db, mail):
    a, b, c = await office.propose(*(LETTER | {"body": str(n)} for n in range(3)))
    past = utcnow() - timedelta(seconds=1)
    await approvals.approve(db, b.id, b.digest, "Ann")
    await approvals.approve(db, c.id, c.digest, "Ann")
    for action in (a, b, c):
        await age(db, action.id, expires_at=past)
    with pytest.raises(DecisionError) as e:
        await approvals.approve(db, a.id, a.digest, "Ann")
    assert e.value.key == "expired"
    assert not await toolbox.execute(db, b.id)
    assert await approvals.sweep(db) == []
    assert [x.status for x in await office.actions()] == ["expired"] * 3 and mail.sent == []


# Carrying out


@pytest.mark.parametrize(
    "error, expected",
    [(ToolError("no such address"), "failed"), (ConnectionResetError("https://x/?token=s3"), "unknown")],
)
async def test_an_error_leaves_the_outcome_open_unless_the_tool_is_sure(office, db, mail, error, expected):
    (action,) = await office.propose()
    mail.error = error
    await approvals.approve(db, action.id, action.digest, "Ann")
    await toolbox.execute(db, action.id)
    assert await status(db, action.id) == expected
    assert "s3" not in (await office.actions())[0].result
    assert await approvals.sweep(db) == [] and not await toolbox.execute(db, action.id)
    assert len(mail.sent) == 1


async def test_a_timeout_leaves_the_outcome_unknown(office, db, mail, monkeypatch):
    (action,) = await office.propose()
    monkeypatch.setattr(toolbox, "TOOL_TIMEOUT_SECONDS", 0.05)
    mail.gate = asyncio.Event()
    await approvals.approve(db, action.id, action.digest, "Ann")
    await toolbox.execute(db, action.id)
    assert await status(db, action.id) == "unknown"


async def test_a_process_that_dies_half_way_leaves_it_to_a_person(office, db, mail):
    (action,) = await office.propose()
    await approvals.approve(db, action.id, action.digest, "Ann")
    mail.error = asyncio.CancelledError()  # what the tool sees when its process is stopped
    with pytest.raises(asyncio.CancelledError):
        await toolbox.execute(db, action.id)
    mail.error = None
    assert await status(db, action.id) == "executing"
    assert not await toolbox.execute(db, action.id)  # the queue delivers the message again
    assert await approvals.sweep(db) == [] and await status(db, action.id) == "executing"  # may still be at it

    await age(db, action.id, started_at=utcnow() - approvals.STALE - timedelta(seconds=1))
    assert await approvals.sweep(db) == [] and await status(db, action.id) == "unknown"
    assert not await toolbox.execute(db, action.id) and len(mail.sent) == 1
    assert "a person has to check" in await office.news()
    with pytest.raises(DecisionError):
        await approvals.approve(db, action.id, action.digest, "Ann")

    await approvals.resolve(db, action.id, "done", "Ann", "Bob has it")
    with pytest.raises(DecisionError):
        await approvals.resolve(db, action.id, "failed", "Ben")
    assert "Outcome confirmed by: Ann" in await office.news()


async def test_a_slow_process_still_reports_what_really_happened(office, db):
    (action,) = await office.propose()
    await approvals.approve(db, action.id, action.digest, "Ann")
    assert await approvals.begin(db, action.id, None)
    await age(db, action.id, started_at=utcnow() - approvals.STALE - timedelta(seconds=1))
    await approvals.sweep(db)
    await approvals.finish(db, action.id, "done", "sent after all")
    assert await status(db, action.id) == "done"


# Receipts


async def test_a_done_action_has_a_receipt_of_what_was_approved(office, db, mail, monkeypatch):
    (action,) = await office.propose()
    monkeypatch.setattr(mail, "effect", Effect("sent", ref="<17@example.org>", version="3"))
    await approvals.approve(db, action.id, action.digest, "Ann")
    assert await receipts(db, action.id) == []
    await toolbox.execute(db, action.id)
    (receipt,) = await receipts(db, action.id)
    assert (receipt.source, receipt.digest, receipt.exact, receipt.by) == ("response", action.digest, True, None)
    assert (receipt.text, receipt.ref, receipt.version) == ("sent", "<17@example.org>", "3")
    assert (await office.actions())[0].result == "sent"


@pytest.mark.parametrize("error", [ToolError("no such address"), ConnectionResetError()])
async def test_without_an_effect_there_is_no_receipt(office, db, mail, error):
    (action,) = await office.propose()
    mail.error = error
    await approvals.approve(db, action.id, action.digest, "Ann")
    await toolbox.execute(db, action.id)
    assert await receipts(db, action.id) == []


async def test_status_and_receipt_are_written_together_or_not_at_all(office, db, monkeypatch):
    (action,) = await office.propose()
    await approvals.approve(db, action.id, action.digest, "Ann")
    await approvals.begin(db, action.id, None)

    async def breaks(*args):
        raise ConnectionResetError

    with monkeypatch.context() as m:
        m.setattr(approvals, "_receipt", breaks)
        with pytest.raises(ConnectionResetError):
            await approvals.finish(db, action.id, "done", "sent")
    assert (await status(db, action.id), await receipts(db, action.id)) == ("executing", [])
    assert "Status: done" not in await office.news()


@pytest.mark.parametrize("word, sources", [("done", ["person", "response"]), ("failed", ["response"])])
async def test_an_answer_after_a_persons_word_is_kept_beside_it(office, db, word, sources):
    (action,) = await office.propose()
    await approvals.approve(db, action.id, action.digest, "Ann")
    await approvals.begin(db, action.id, None)
    await age(db, action.id, started_at=utcnow() - approvals.STALE - timedelta(seconds=1))
    await approvals.sweep(db)
    await approvals.resolve(db, action.id, word, "Ann", "I asked Bob")
    for _ in range(2):  # the journal is written again if it seemed to fail
        await approvals.finish(db, action.id, "done", "sent after all")
    found = await receipts(db, action.id)
    assert [r.source for r in found] == sources and found[-1].text == "sent after all"
    if word == "done":
        assert (found[0].by, found[0].text) == ("Ann", "I asked Bob")
    assert ((await office.actions())[0].status, (await office.actions())[0].result) == (word, "I asked Bob")


async def test_an_approved_action_whose_message_got_lost_is_found(office, db):
    (action,) = await office.propose()
    await approvals.approve(db, action.id, action.digest, "Ann")
    assert await approvals.sweep(db) == []
    await age(db, action.id, decided_at=utcnow() - timedelta(minutes=1))
    assert await approvals.sweep(db) == [action.id]


async def test_a_connector_that_is_gone_fails_the_action(office, db, monkeypatch):
    (action,) = await office.propose()
    await approvals.approve(db, action.id, action.digest, "Ann")
    monkeypatch.setattr(toolbox, "plugins", {})
    assert not await toolbox.execute(db, action.id)
    assert await status(db, action.id) == "failed"


# The task they belong to


async def test_sending_a_task_back_or_ending_it_takes_its_proposals_back(office, db, mail):
    await office.propose()
    office.agent.calls = [("mail.send", LETTER)]
    await office.answer("rework", "Shorter")
    old, new = await office.actions()
    assert (old.status, new.status) == ("withdrawn", "pending")
    assert "the task went back to the employee" in office.agent.specs[1].prompt

    await approvals.approve(db, new.id, new.digest, "Ann")
    await office.factory.engine.cancel(office.item_id)
    assert not await toolbox.execute(db, new.id) and mail.sent == []
    assert "no longer yours" in await call(office.agent.specs[1].employee, "mail.send", LETTER | {"body": "x"})

    await office.factory.engine.delete(office.item_id)
    assert [(a.status, a.item_id) for a in await office.actions()] == [("withdrawn", None)] * 2


async def test_an_accepted_task_still_gets_the_result(office, db):
    (action,) = await office.propose()
    await office.answer("accept")
    await approvals.approve(db, action.id, action.digest, "Ann")
    await toolbox.execute(db, action.id)
    assert "Status: done" in await office.news()


async def test_a_decision_does_not_hide_the_error_of_a_later_run(office, db):
    from app.steps import latest_artifacts

    (action,) = await office.propose()
    async with db.session() as s:
        s.add(Artifact(item_id=office.item_id, name="error", content="boom"))
        await s.commit()
    await approvals.reject(db, action.id, "Ann")
    assert "error" in await latest_artifacts(office.factory.engine, office.item_id)


# Chat


class MailChat(Chat):
    def __init__(self, db, store):
        super().__init__(db, store)
        self.agent = self.service.runner = Agent()

    async def begin(self, **kw):
        employee_id = await self.hire()
        async with self.db.session() as s:
            await s.execute(update(Employee).values(connectors=["mail"], permissions=ALLOWED))
            await s.commit()
        await self.invite(employee_id, **kw)
        self.messenger.texts()
        return self

    async def asks(self, *letters, **kw) -> list[str]:
        self.agent.calls = [("mail.send", letter) for letter in letters or (LETTER,)]
        return await self.says("Write to Bob", **kw)

    async def press(self, label, sender="7", chat="7", data=None, private=True) -> tuple[str, list[str]]:
        """What the press is answered with, and the messages that follow."""
        data = data or self.messenger.buttons[label]
        await self.service._store(Press("p", chat, "5", sender, "en", data, private))
        await self.service.finish_executing()
        await self.service.deliver()
        answers, self.messenger.acks = self.messenger.acks, []
        return (answers[0][0] if answers else ""), self.messenger.texts()


@pytest.fixture
async def chat(db, store, mail):
    return await MailChat(db, store).begin()


async def test_chat_shows_the_action_and_a_press_carries_it_out(chat, mail):
    answer, card = await chat.asks(LETTER | {"body": "Dear Bob,\nto: eve@example.com"})
    assert answer == "I propose a letter."
    assert "to: bob@example.com\nbody:\n│ Dear Bob,\n│ to: eve@example.com" in card
    assert mail.sent == []
    ack, texts = await chat.press("Do it")
    assert "Approved" in ack and texts[0].startswith("Done: mail.send") and "message id 17" in texts[0]
    (action,) = await chat.all(EmployeeAction)
    assert action.decided_by == "Bob <b> (telegram: 7)"

    await chat.says("Thanks")
    assert "Status: done" in chat.agent.specs[1].prompt
    await chat.says("Bye")
    assert "<your_actions>" not in chat.agent.specs[2].prompt


async def test_chat_a_second_press_does_nothing(chat, mail):
    await chat.asks()
    yes, no = chat.messenger.buttons["Do it"], chat.messenger.buttons["Reject"]
    press = [Press("p", "7", "5", "7", "en", yes, True)] * 3
    await asyncio.gather(*(chat.service.press(p) for p in press))
    await chat.service.finish_executing()
    assert len(mail.sent) == 1
    chat.messenger.acks.clear()
    ack, _ = await chat.press("", data=no)
    assert "decided already" in ack and len(mail.sent) == 1


async def test_chat_only_the_person_asked_may_press(chat, mail, db):
    await chat.asks()
    other = await chat.hire("boris")
    await chat.invite(other, sender="8")
    chat.messenger.texts()
    for who in ({"sender": "8"}, {"sender": "8", "chat": "8"}, {"chat": "8"}, {"private": False}):
        ack, texts = await chat.press("Do it", **who)
        assert "Approved" not in ack and texts == []
    async with db.session() as s:
        await s.execute(update(Conversation).values(active=False))
        await s.commit()
    assert "can't decide" in (await chat.press("Do it"))[0]
    (action,) = await chat.all(EmployeeAction)
    assert (action.status, mail.sent) == ("pending", [])


async def test_chat_buttons_stop_working_when_the_channel_is_turned_off(chat, mail, db):
    await chat.asks()
    async with db.session() as s:
        await s.execute(update(Employee).values(chat_channels=[]))
        await s.commit()
    assert "can't decide" in (await chat.press("Do it"))[0]
    (action,) = await chat.all(EmployeeAction)
    assert (action.status, mail.sent) == ("pending", [])


async def test_chat_a_button_with_another_digest_is_refused(chat, mail):
    await chat.asks()
    choice, action_id, _ = chat.messenger.buttons["Do it"].split(":")
    assert "doesn't fit" in (await chat.press("", data=f"{choice}:{action_id}:{'0' * 16}"))[0]
    assert mail.sent == []


async def test_chat_reject_expire_and_unknown_are_told(chat, mail, db):
    await chat.asks()
    ack, texts = await chat.press("Reject")
    assert "Rejected" in ack and "Rejected" in texts[0]

    await chat.asks()
    action = (await chat.all(EmployeeAction))[-1]
    await age(db, action.id, expires_at=utcnow())
    ack, texts = await chat.press("Do it")
    assert "Too late" in ack and "Time is up" in texts[0] and mail.sent == []

    mail.error = ConnectionResetError()
    await chat.asks()
    _, texts = await chat.press("Do it")
    assert "Outcome unknown" in texts[0] and set(chat.messenger.buttons) == {"It was done", "It was not done"}
    ack, texts = await chat.press("It was done")
    assert "Noted" in ack and texts[0].startswith("Done") and len(mail.sent) == 1


async def test_chat_a_turn_cut_short_shows_its_proposal_once(chat):
    chat.agent.dies = True
    chat.agent.calls = [("mail.send", LETTER)]
    await chat.service.receive(msg("Write to Bob"))
    (conversation_id,) = await chat.service.waiting()
    with pytest.raises(asyncio.CancelledError):
        await chat.service.answer(conversation_id)
    await chat.service.deliver()
    assert chat.messenger.texts() == []

    chat.agent.calls = [("mail.send", LETTER)]
    texts = await chat.settle()
    assert "Status: pending" in chat.agent.specs[1].prompt
    assert len(texts) == 2 and len(await chat.all(EmployeeAction)) == 1


async def test_chat_a_turn_without_an_answer_leaves_no_proposal(chat):
    chat.agent.fails = True
    assert await chat.asks() == ["I couldn't finish the answer. Please try again or put it differently."]
    assert [a.status for a in await chat.all(EmployeeAction)] == ["withdrawn"]


async def test_chat_an_action_approved_elsewhere_is_reported_here(chat, db):
    await chat.asks()
    (action,) = await chat.all(EmployeeAction)
    await approvals.approve(db, action.id, action.digest, "api")
    await toolbox.execute(db, action.id)  # as the worker does
    await chat.service.deliver()
    assert chat.messenger.texts()[0].startswith("Done")


async def test_chat_a_long_letter_is_shown_whole_with_one_set_of_buttons(chat):
    body = "\n".join(f"line {n} " + "word " * 150 for n in range(12))
    _, *cards = await chat.asks(LETTER | {"body": body})
    assert len(cards) > 1 and all(len(c) <= 4096 for c in cards)
    shown = "\n".join(cards).replace("\n┆ ", "")
    assert all(line in shown for line in body.split("\n"))
    # Every message inside the letter begins with the mark of a quoted line.
    assert all(c[0] in "│┆" for c in cards[1:])
    assert [m.buttons for m in await chat.all(ChatMessage) if m.action_id] == [False] * (len(cards) - 1) + [True]


async def test_chat_in_russian(db, store, mail):
    chat = await MailChat(db, store).begin(language="ru")
    assert "Ждёт вашего подтверждения: mail.send" in (await chat.asks())[1]
    assert (await chat.press("Выполнить"))[1][0].startswith("Выполнено")


def test_nothing_in_the_arguments_can_hide():
    shown = describe({"to\nx": "a\u202eb\u200b", "n": 5, "empty": "", "list": ["я", 1], "long": "z" * 1100})
    assert shown[:4] == ["to\\nx: a\\u202eb\\u200b", "n: 5", 'empty: ""', 'list: ["я", 1]']
    assert [line[0] for line in shown[5:]] == ["│", "┆", "┆"]
    assert all(len(p) <= 100 for p in pack(shown, 100))


# API


async def _api_action(client, db) -> tuple[dict, dict]:
    client.post("/projects", json={"slug": "office"})
    body = {"slug": "anna", "name": "Anna", "role": "support", "connectors": ["mail"], "permissions": ALLOWED}
    employee = client.post("/projects/office/employees", json=body).json()
    item = client.post("/projects/office/items", json={"title": "Reply", "employee": "anna", "start": True}).json()
    async with db.session() as s:
        version = (await s.get(WorkItem, item["id"])).version
    origin = ActionOrigin(item_id=item["id"], step=version)
    await approvals.propose(db, "office", "anna", origin, "mail", "send", LETTER)
    (action,) = client.get("/projects/office/actions", params={"status": "pending"}).json()
    return employee, action


async def test_api_approves_what_was_seen(client, db, mail):
    _, action = await _api_action(client, db)
    assert (action["employee"], action["args"], action["status"]) == ("anna", LETTER, "pending")
    url = f"/actions/{action['id']}"
    assert client.post(f"{url}/approve", json={}).status_code == 422
    assert client.post(f"{url}/approve", json={"digest": "0" * 64}).status_code == 409
    assert client.actions_enqueued == []
    r = client.post(f"{url}/approve", json={"digest": action["digest"], "by": "Ann"})
    assert (r.status_code, r.json()["status"], r.json()["decided_by"]) == (202, "approved", "api: Ann")
    assert client.post(f"{url}/approve", json={"digest": action["digest"]}).status_code == 409
    assert client.post(f"{url}/reject", json={}).status_code == 409
    assert client.post(f"{url}/resolve", json={"outcome": "done"}).status_code == 409
    assert client.actions_enqueued == [action["id"]]
    await toolbox.execute(db, action["id"])
    assert client.get(url).json()["result"] == "message id 17"
    (receipt,) = client.get(url).json()["receipts"]
    assert (receipt["source"], receipt["digest"], receipt["exact"]) == ("response", action["digest"], True)
    assert client.get("/projects/office/actions").json()[0]["receipts"] == [receipt]
    assert client.get("/projects/office/actions", params={"status": "pending"}).json() == []
    assert client.get("/actions/nope").status_code == client.post("/actions/nope/reject", json={}).status_code == 404


async def test_the_board_counts_and_shows_what_waits(client, db, mail):
    _, action = await _api_action(client, db)
    assert action["shown"] == [["to", "bob@example.com"], ["body", "Dear Bob"]]
    assert approvals.shown({"to": "a\u202eb", "n": 5}) == [("to", "a\\u202eb"), ("n", "5")]

    def waiting() -> str:
        return client.get("/projects/office/board").headers["x-pending-actions"]

    assert waiting() == "1"
    async with db.session() as s:
        await s.execute(update(EmployeeAction).values(status="unknown"))
        await s.commit()
    assert waiting() == "1"  # somebody has to check it
    client.post(f"/actions/{action['id']}/resolve", json={"outcome": "failed"})
    assert waiting() == "0"


async def test_mcp_server_decides_too(client, db, mail, monkeypatch):
    import httpx

    from app import mcp_server
    from app.api import app

    monkeypatch.setattr(mcp_server, "transport", httpx.ASGITransport(app=app))
    monkeypatch.setattr(mcp_server, "base_url", "http://localhost")
    _, action = await _api_action(client, db)
    (listed,) = await mcp_server.list_actions("office")
    assert listed["args"] == LETTER and "shown" not in listed
    with pytest.raises(mcp_server.ToolError, match="409"):
        await mcp_server.approve_action(action["id"], "0" * 64)
    approved = await mcp_server.approve_action(action["id"], listed["digest"], by="Ann")
    assert approved["status"] == "approved" and client.actions_enqueued == [action["id"]]
    with pytest.raises(mcp_server.ToolError, match="409"):
        await mcp_server.reject_action(action["id"])


async def test_api_closing_a_chat_withdraws_its_actions(client, db, store, mail):
    chat = await MailChat(db, store).begin()
    await chat.asks()
    (conversation,) = await chat.all(Conversation)
    assert client.post(f"/conversations/{conversation.id}/close").status_code == 204
    assert [a.status for a in await chat.all(EmployeeAction)] == ["withdrawn"]


async def test_api_permissions_name_tools_the_employee_has(client, db, mail):
    employee, _ = await _api_action(client, db)
    assert client.get("/employees/options").json()["connectors"][0]["writes"] == ["mail.send", "mail.purge"]
    url = f"/employees/{employee['id']}"
    for wrong in ({"mail.find": "approve"}, {"crm.x": "approve"}, {"mail.send": "allow"}):
        assert client.patch(url, json={"permissions": wrong}).status_code == 422, wrong
    assert client.patch(url, json={"connectors": []}).json()["permissions"] == {}
    assert client.patch(url, json={"connectors": ["mail"]}).json()["permissions"] == {}
    assert client.patch(url, json={"permissions": {"mail.send": "deny"}}).json()["permissions"] == {"mail.send": "deny"}


def test_the_agent_is_told_that_a_call_only_proposes(mail):
    tool = toolbox._proposal("mail", mail.tools[1], SimpleNamespace(), SimpleNamespace())
    assert tool.description.startswith("Send a letter.") and "changes nothing yet" in tool.description
