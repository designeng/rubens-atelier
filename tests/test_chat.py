import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import select

from app.budget import project_spending
from app.chat import BOT_KEY, Button, Incoming, Press, SendError
from app.chat.service import MAX_ATTEMPTS, ChatService, create_invite, split
from app.chat.telegram import Telegram, TelegramBotSettings, TelegramError
from app.config import settings
from app.db import ChatMessage, Contact, Conversation, Employee, Note, Project
from app.models import FailureReason
from app.runner import AgentOutcome
from app.scheduler import PAUSED


class FakeMessenger:
    name, max_text = "telegram", 4096

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.errors: list[SendError] = []
        self.buttons: dict[str, str] = {}  # data by label, of the latest message that had some
        self.acks: list[tuple[str, bool]] = []

    async def send(self, chat_id, text, buttons=()):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((chat_id, text))
        if buttons:
            self.buttons = {b.label: b.data for b in buttons}

    async def acknowledge(self, press, text, *, close):
        self.acks.append((text, close))

    async def typing(self, chat_id):
        pass

    def texts(self) -> list[str]:
        out = [t for _, t in self.sent]
        self.sent.clear()
        return out


class Agent:
    def __init__(self):
        self.specs, self.resumes = [], []
        self.reply = "It costs 10 euros."
        self.fail_resume = False
        self.during = None
        self.costs: dict[str, float] = {}

    async def __call__(self, spec, *, cwd, resume, emit):
        self.specs.append(spec)
        self.resumes.append(resume)
        if resume and self.fail_resume:
            return AgentOutcome(resume, None, True, error="no such session", failure=FailureReason.model_error)
        await emit("session", {"session_id": f"s{len(self.specs)}"})
        await emit("context", {"tokens": 1000})
        if self.during:
            await self.during()
        session = resume or f"s{len(self.specs)}"
        self.costs[session] = self.costs.get(session, 0.0) + 0.1  # Claude reports the session's total
        return AgentOutcome(session, self.reply, False, cost_usd=self.costs[session], num_turns=1)


ids = iter(range(1, 10_000))


def msg(text, sender="7", chat=None, language="en", private=True) -> Incoming:
    return Incoming(f"bot:{next(ids)}", chat or sender, sender, "Bob <b>", language, text, private)


class Chat:
    def __init__(self, db, store):
        self.db, self.store = db, store
        self.messenger, self.agent = FakeMessenger(), Agent()
        self.service = ChatService(db, store, self.messenger, "w1", runner=self.agent)

    async def hire(self, slug="anna", project="office", budget=None) -> str:
        async with self.db.session() as s:
            p = await s.scalar(select(Project).where(Project.slug == project))
            if p is None:
                p = Project(slug=project, budget_usd=budget)
                s.add(p)
                await s.flush()
            e = Employee(project_id=p.id, slug=slug, name=slug.title(), role="sales", chat_channels=["telegram"])
            s.add(e)
            await s.commit()
            return e.id

    async def invite(self, employee_id, **kw):
        code, _ = await create_invite(self.store.r, employee_id)
        await self.service.receive(msg(f"/start {code}", **kw))
        return code

    async def says(self, text, **kw) -> list[str]:
        """What comes back after `text` is received, answered and delivered."""
        await self.service.receive(msg(text, **kw))
        return await self.settle()

    async def settle(self) -> list[str]:
        while waiting := await self.service.waiting():
            for conversation_id in waiting:
                await self.service.answer(conversation_id)
        await self.service.deliver()
        return self.messenger.texts()

    async def all(self, model):
        async with self.db.session() as s:
            return list(await s.scalars(select(model)))


@pytest.fixture
def chat(db, store):
    return Chat(db, store)


async def test_a_chat_is_told_of_changed_settings_once(chat):
    employee_id = await chat.hire()
    await chat.invite(employee_id)
    await chat.says("hi")
    await chat.says("again")
    async with chat.db.session() as s:
        (await s.get_one(Employee, employee_id)).instructions = "Quote in dollars."
        await s.commit()
    await chat.says("and now?")
    await chat.says("thanks")

    told = ["Quote in dollars." in spec.prompt for spec in chat.agent.specs]
    assert told == [False, False, True, False]
    assert chat.agent.resumes[2] == "s1"


async def test_a_colleague_gets_in_with_an_invite_and_gets_answers(chat):
    await chat.invite(await chat.hire())
    assert "I'm Anna" in chat.messenger.texts()[0]
    assert await chat.says("/how much?") == ["It costs 10 euros."]
    assert await chat.says("And yearly?") == ["It costs 10 euros."]

    first, second = chat.agent.specs
    assert (first.employee.project, first.employee.slug) == ("office", "anna")
    assert "You are Anna" in first.prompt and "/how much?" in first.prompt
    assert first.max_budget_usd == settings.chat_max_budget_usd
    # The session goes on, so only the new message is sent, and never as a bare "/command".
    assert chat.agent.resumes == [None, "s1"]
    assert second.prompt.startswith('<message from="Bob b"') and "how much" not in second.prompt


async def test_strangers_and_groups_are_ignored(chat):
    code = await chat.invite(await chat.hire())
    chat.messenger.texts()
    assert await chat.says("hello", sender="8") == []
    assert await chat.says("hello", sender="8", chat="7") == []  # somebody else in the colleague's chat
    assert await chat.says("hello", private=False) == []
    assert "not valid" in (await chat.says(f"/start {code}", sender="8"))[0]  # used already
    assert "не подходит" in (await chat.says("/start", sender="8", language="ru"))[0]
    assert chat.agent.specs == [] and await chat.all(ChatMessage) == []


async def test_pressing_start_again_does_not_lock_out(chat):
    code = await chat.invite(await chat.hire())
    chat.messenger.texts()
    assert "I'm Anna" in (await chat.says(f"/start {code}"))[0]


async def test_a_new_invite_moves_the_chat_to_the_other_employee(chat):
    await chat.invite(await chat.hire("anna"))
    await chat.invite(await chat.hire("boris"))
    await chat.says("hi")
    assert chat.agent.specs[0].employee.slug == "boris"
    assert sorted(c.active for c in await chat.all(Conversation)) == [False, True]
    assert len(await chat.all(Contact)) == 1


async def test_a_message_delivered_twice_is_answered_once(chat):
    await chat.invite(await chat.hire())
    m = msg("hi")
    await chat.service.receive(m)
    await chat.service.receive(m)
    await chat.settle()
    assert len(chat.agent.specs) == 1


async def test_what_is_written_during_a_turn_is_answered_by_the_next(chat):
    await chat.invite(await chat.hire())
    chat.messenger.texts()

    async def during():
        chat.agent.during = None
        await chat.service.receive(msg("one more thing"))

    chat.agent.during = during
    assert len(await chat.says("hi")) == 2
    assert "one more thing" in chat.agent.specs[1].prompt


async def test_a_lost_session_starts_over_with_the_conversation_so_far(chat):
    await chat.invite(await chat.hire())
    await chat.says("How much is Basic?")
    chat.agent.fail_resume = True
    assert await chat.says("And Pro?") == ["It costs 10 euros."]
    assert chat.agent.resumes == [None, "s1", None]
    prompt = chat.agent.specs[-1].prompt
    assert "Bob b: How much is Basic?" in prompt and "You: It costs 10 euros." in prompt
    assert prompt.count("And Pro?") == 1


async def test_a_large_session_is_not_resumed(chat, monkeypatch):
    monkeypatch.setattr(settings, "resume_max_context_tokens", 500)
    await chat.invite(await chat.hire())
    await chat.says("one")
    await chat.says("two")
    assert chat.agent.resumes == [None, None]


async def test_new_topic_forgets_the_conversation(chat):
    await chat.invite(await chat.hire())
    await chat.says("The secret word is plum")
    assert "New topic" in (await chat.says("/new"))[0]
    await chat.says("hi")
    assert chat.agent.resumes == [None, None]
    assert "plum" not in chat.agent.specs[-1].prompt


async def test_new_topic_during_a_turn_does_not_get_the_old_session(chat):
    await chat.invite(await chat.hire())

    async def during():
        chat.agent.during = None
        await chat.service.receive(msg("/new"))

    chat.agent.during = during
    await chat.says("old topic")
    assert (await chat.all(Conversation))[0].session_id is None


async def test_chats_count_towards_the_projects_budget(chat):
    await chat.invite(await chat.hire(budget=0.15))
    chat.messenger.texts()
    await chat.says("one")
    await chat.says("two")
    assert chat.agent.specs[1].max_budget_usd == pytest.approx(0.05)
    assert "budget" in (await chat.says("three"))[0]
    assert len(chat.agent.specs) == 2
    async with chat.db.session() as s:
        project = await s.scalar(select(Project))
        assert (await project_spending(s, project.id)).project == pytest.approx(0.2)


async def test_no_turns_while_agents_are_paused(chat, redis):
    await chat.invite(await chat.hire())
    chat.messenger.texts()
    await redis.set(PAUSED, "by operator")
    assert "write again later" in (await chat.says("hi"))[0]
    assert chat.agent.specs == []


async def test_a_turn_that_keeps_dying_is_given_up(chat, monkeypatch):
    await chat.invite(await chat.hire())
    chat.messenger.texts()
    await chat.service.receive(msg("hi"))
    (conversation_id,) = await chat.service.waiting()

    async def die(*args, **kwargs):
        raise RuntimeError("killed")

    with monkeypatch.context() as m:
        m.setattr("app.chat.service.execute_task", die)
        for _ in range(MAX_ATTEMPTS):
            with pytest.raises(RuntimeError):
                await chat.service.answer(conversation_id)
    assert "couldn't finish" in (await chat.settle())[0]


async def test_only_an_inactive_employee_or_closed_chat_stops_answers(chat):
    employee_id = await chat.hire()
    await chat.invite(employee_id)
    chat.messenger.texts()
    async with chat.db.session() as s:
        (await s.get(Employee, employee_id)).active = False
        await s.commit()
    assert "not taking tasks" in (await chat.says("hi"))[0]
    async with chat.db.session() as s:
        (await s.scalar(select(Conversation))).active = False
        await s.commit()
    assert await chat.says("hi") == []


async def test_the_employee_reads_its_notes(chat):
    employee_id = await chat.hire()
    async with chat.db.session() as s:
        project_id = (await s.get(Employee, employee_id)).project_id
        note = Note(project_id=project_id, employee_id=employee_id, title="Tone", content="Be warm.", created_by="user")
        s.add(note)
        await s.commit()
    await chat.invite(employee_id)
    await chat.says("hi")
    assert "Be warm." in chat.agent.specs[0].prompt


async def test_answers_are_sent_in_order_and_retried(chat):
    await chat.invite(await chat.hire())
    chat.messenger.texts()
    chat.agent.reply = "a" * 4000 + "\n" + "b" * 200
    chat.messenger.errors = [SendError("HTTP 500")]
    assert await chat.says("hi") == []  # the second part waits for the first
    async with chat.db.session() as s:
        first = await s.scalar(select(ChatMessage).where(ChatMessage.next_attempt_at.is_not(None)))
        assert first.error == "HTTP 500"
        first.next_attempt_at = first.created_at
        await s.commit()
    await chat.service.deliver()
    assert [t[0] for t in chat.messenger.texts()] == ["a", "b"]


async def test_a_person_who_blocked_the_bot_is_not_tried_again(chat):
    await chat.invite(await chat.hire())
    chat.messenger.errors = [SendError("HTTP 403", permanent=True)]
    await chat.says("hi")
    out = [m for m in await chat.all(ChatMessage) if m.direction == "out"]
    assert (out[0].next_attempt_at, out[0].handled_at, out[0].error) == (None, None, "HTTP 403")


async def test_loops_answer_chats_side_by_side(chat):
    for sender in ("7", "8"):
        await chat.invite(await chat.hire(f"e{sender}"), sender=sender)
    chat.messenger.texts()
    both = asyncio.Barrier(2)  # passes only if the two turns run at once

    async def during():
        await both.wait()

    chat.agent.during = during
    loops = [asyncio.create_task(c) for c in (chat.service.answer_loop(), chat.service.deliver_loop())]
    try:
        for sender in ("7", "8"):
            await chat.service.receive(msg("hi", sender=sender))
        async with asyncio.timeout(5):
            while len(chat.messenger.sent) < 2:
                await asyncio.sleep(0.01)
    finally:
        for loop in loops:
            loop.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
    assert {c for c, _ in chat.messenger.sent} == {"7", "8"}


@pytest.mark.parametrize("text", ["word " * 50, "x" * 95, "🙂" * 33, "line\n" * 30])
def test_split_keeps_everything_within_the_limit(text):
    parts = split(text, 20)
    assert all(len(p.encode("utf-16-le")) // 2 <= 20 for p in parts)
    assert "".join("".join(parts).split()) == "".join(text.split())


# Telegram


def telegram(handler) -> Telegram:
    return Telegram(TelegramBotSettings(token="42:s3cret"), httpx.MockTransport(handler))


async def test_telegram_confirms_updates_with_the_next_call():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        sender = {"id": 7, "first_name": "Bob", "language_code": "ru"}
        message = {"message_id": 5, "from": sender, "chat": {"id": 7, "type": "private"}}
        updates = [
            {"update_id": 100, "message": message | {"text": "hi"}},
            {"update_id": 101, "message": message | {"photo": []}},
            {"update_id": 102, "edited_message": message},
        ]
        return httpx.Response(200, json={"ok": True, "result": updates})

    bot = telegram(handler)
    first, second = await bot.receive()
    assert first == Incoming("42:5", "7", "7", "Bob", "ru", "hi", True)
    assert second == replace(first, text=None)
    await bot.receive()
    assert "offset" not in calls[0] and calls[1]["offset"] == 103


async def test_telegram_sends_buttons_and_receives_presses():
    calls = []

    def handler(request):
        method, body = request.url.path.rsplit("/", 1)[1], json.loads(request.content)
        calls.append((method, body))
        if method == "answerCallbackQuery":
            return httpx.Response(400, json={"ok": False, "description": "query is too old"})
        query = {
            "id": "99", "from": {"id": 7, "language_code": "ru"}, "data": "yes:1",
            "message": {"message_id": 5, "chat": {"id": 7, "type": "private"}},
        }
        result = [{"update_id": 100, "callback_query": query}] if method == "getUpdates" else {}
        return httpx.Response(200, json={"ok": True, "result": result})

    bot = telegram(handler)
    await bot.send("7", "Sure?", [Button("Yes", "yes:1"), Button("No", "no:1")])
    row = [{"text": "Yes", "callback_data": "yes:1"}, {"text": "No", "callback_data": "no:1"}]
    assert calls[0][1]["reply_markup"] == {"inline_keyboard": [row]}

    (press,) = await bot.receive()
    assert press == Press("99", "7", "5", "7", "ru", "yes:1", True)
    assert calls[1][1]["allowed_updates"] == ["message", "callback_query"]
    await bot.acknowledge(press, "ok", close=True)  # a refusal is no reason to fail
    assert [m for m, _ in calls[2:]] == ["answerCallbackQuery", "editMessageReplyMarkup"]
    assert calls[3][1] == {"chat_id": "7", "message_id": 5, "reply_markup": {"inline_keyboard": []}}


@pytest.mark.parametrize("status, permanent", [(403, True), (400, True), (429, False), (502, False)])
async def test_telegram_errors_tell_whether_to_try_again_and_hide_the_token(status, permanent):
    body = {"ok": False, "description": "no", "parameters": {"retry_after": 9}}
    bot = telegram(lambda _: httpx.Response(status, json=body))
    with pytest.raises(SendError) as e:
        await bot.send("7", "hi")
    assert (e.value.permanent, e.value.retry_after) == (permanent, 9)
    with pytest.raises(TelegramError) as t:
        await bot.receive()
    assert "s3cret" not in f"{e.value} {t.value}"


async def test_turning_the_channel_off_cuts_off_those_already_invited(chat):
    employee_id = await chat.hire()
    await chat.invite(employee_id)
    chat.messenger.texts()

    async def channels(value):
        async with chat.db.session() as s:
            (await s.get_one(Employee, employee_id)).chat_channels = value
            await s.commit()

    await channels([])
    assert await chat.says("how much?") == ["Talking to this employee here is turned off."]
    await chat.invite(employee_id, sender="8")  # an invite made before it was turned off
    assert "not valid" in chat.messenger.texts()[0]
    assert not chat.agent.specs

    await channels(["telegram"])
    assert await chat.says("and now?") == ["It costs 10 euros."]


# API


async def test_api_invites_and_shows_and_closes_conversations(client, db, redis):
    client.post("/projects", json={"slug": "office"})
    anna = client.post("/projects/office/employees", json={"slug": "anna", "name": "Anna", "role": "sales"}).json()
    invites = f"/employees/{anna['id']}/invites"
    assert anna["chat_channels"] == [] and client.post(invites).status_code == 409
    client.patch(f"/employees/{anna['id']}", json={"chat_channels": ["telegram"]})
    assert client.post(invites).json()["url"] is None  # the bot has never run
    await redis.set(BOT_KEY, "https://t.me/bot?start=")
    invite = client.post(invites).json()
    code = invite["command"].removeprefix("/start ")
    assert invite["url"] == f"https://t.me/bot?start={code}"
    assert not any(code in key for key in await redis.keys("*"))

    chat = Chat(db, client.app.state.store)
    await chat.service.receive(msg(invite["command"]))
    await chat.says("hi")
    (conversation,) = client.get("/projects/office/conversations").json()
    assert (conversation["employee"], conversation["contact"], conversation["active"]) == ("anna", "Bob <b>", True)
    url = f"/conversations/{conversation['id']}"
    assert [m["direction"] for m in client.get(f"{url}/messages").json()] == ["in", "out"]
    assert client.get("/projects").json()[0]["spent_usd"] == pytest.approx(0.1)

    assert client.post(f"{url}/close").status_code == 204
    assert client.get("/projects/office/conversations").json()[0]["active"] is False
    client.patch(f"/employees/{anna['id']}", json={"active": False})
    assert client.post(invites).status_code == 409
    assert client.post("/employees/nobody/invites").status_code == 404
