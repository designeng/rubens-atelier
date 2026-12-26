"""What happens to a chat message: who may write, the employee's turn, sending the answer."""

import asyncio
import contextlib
import hashlib
import logging
import re
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .. import approvals, employees, memory, toolbox
from ..budget import project_spending
from ..config import settings
from ..db import (
    ChatMessage,
    Contact,
    Conversation,
    Database,
    Employee,
    EmployeeAction,
    Project,
    Schedule,
    aware,
    new_id,
    utcnow,
)
from ..execution import execute_task
from ..models import ActionOrigin, FailureReason, TaskCreate, TaskInfo, TaskStatus
from ..providers import reports_cost, resumable, run_routed
from ..runner import AgentRunner
from ..scheduler import Scheduler
from ..schedules import MESSAGE_PREFIX
from ..store import TaskStore
from . import Button, Incoming, Messenger, MessengerError, Press, SendError

log = logging.getLogger(__name__)

INVITE_TTL = 24 * 3600
MAX_ATTEMPTS = 3  # turns that died with their process before the message is given up
HISTORY_MESSAGES = 30  # a new session reads this much of the conversation so far
HISTORY_LIMIT = 12_000  # characters
RETRY_DELAYS = (5, 30, 120, 600, 3600)  # seconds between attempts to send an answer
TYPING_SECONDS = 4.0
PRESS = re.compile(r"(yes|no|done|failed):([0-9a-f]{32}):([0-9a-f]{16})")  # a Button's data

TEXTS = {
    "en": {
        "hello": (
            "Hello, I'm {name}. Write your question or task here. /new starts a new topic.\n"
            "Our conversation is stored, and the people who run this system can read it."
        ),
        "need_invite": "This invite is not valid (any more). Ask a colleague for a new one.",
        "new_topic": "New topic. I no longer take what we discussed before into account.",
        "text_only": "I can only read text so far.",
        "inactive": "I'm not taking tasks at the moment. Please ask a colleague.",
        "chat_off": "Talking to this employee here is turned off.",
        "budget": "The project's budget is used up, so I can't answer. Please ask a colleague.",
        "later": "I can't answer right now: the limit is reached or agents are paused. Please write again later.",
        "failed": "I couldn't finish the answer. Please try again or put it differently.",
        "approved": "Approved, working on it.",
        "rejected": "Rejected.",
        "resolved": "Noted.",
        "decided": "This has been decided already.",
        "expired": "Too late: the time to decide is up.",
        "changed": "This button doesn't fit the action. Nothing was done.",
        "forbidden": "The employee may no longer do this. Nothing was done.",
        "not_yours": "You can't decide this.",
    },
    "ru": {
        "hello": (
            "Здравствуйте, меня зовут {name}. Напишите сюда вопрос или задачу. /new — начать новую тему.\n"
            "Переписка сохраняется, её могут прочитать администраторы системы."
        ),
        "need_invite": "Приглашение не подходит или уже использовано. Попросите у коллег новое.",
        "new_topic": "Новая тема. То, что мы обсуждали раньше, я больше не учитываю.",
        "text_only": "Пока я понимаю только текст.",
        "inactive": "Сейчас я не беру задачи. Обратитесь, пожалуйста, к коллегам.",
        "chat_off": "Общение с этим сотрудником здесь отключено.",
        "budget": "Бюджет проекта исчерпан, поэтому ответить не получится. Обратитесь, пожалуйста, к коллегам.",
        "later": "Сейчас не могу ответить: исчерпан лимит или работа агентов приостановлена. Напишите позже.",
        "failed": "Не получилось подготовить ответ. Попробуйте ещё раз или сформулируйте иначе.",
        "approved": "Подтверждено, выполняю.",
        "rejected": "Отклонено.",
        "resolved": "Записано.",
        "decided": "Решение по этому действию уже принято.",
        "expired": "Поздно: срок для решения истёк.",
        "changed": "Кнопка не подходит к этому действию. Ничего не выполнено.",
        "forbidden": "Сотруднику это больше не разрешено. Ничего не выполнено.",
        "not_yours": "Вы не можете это решать.",
    },
}


def say(language: str, key: str, **values: str) -> str:
    return TEXTS["ru" if language.lower().startswith("ru") else "en"][key].format(**values)


def _invite_key(code: str) -> str:
    return f"harness:chat:invite:{hashlib.sha256(code.encode()).hexdigest()}"


async def create_invite(redis: Redis, employee_id: str) -> tuple[str, datetime]:
    code = secrets.token_urlsafe(24)  # allowed in a Telegram link: [A-Za-z0-9_-], up to 64
    await redis.set(_invite_key(code), employee_id, ex=INVITE_TTL)
    return code, utcnow() + timedelta(seconds=INVITE_TTL)


def split(text: str, limit: int) -> list[str]:
    """Parts of at most `limit` UTF-16 units (what Telegram counts), cut at line ends or spaces."""
    parts = []
    while text:
        size = end = 0
        for char in text:
            size += 2 if ord(char) > 0xFFFF else 1
            if size > limit:
                break
            end += 1
        if end < len(text):
            cut = max(text.rfind("\n", 0, end), text.rfind(" ", 0, end))
            end = cut if cut > end // 2 else end
        if part := text[:end].strip():
            parts.append(part)
        text = text[end:].lstrip()
    return parts


def _size(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def pack(lines: Sequence[str], limit: int) -> list[str]:
    """Messages made of whole lines, so that each keeps the mark it begins with."""
    parts: list[str] = []
    for line in (piece for line in lines for piece in (split(line, limit) if _size(line) > limit else [line])):
        if parts and _size(parts[-1]) + 1 + _size(line) <= limit:
            parts[-1] += f"\n{line}"
        else:
            parts.append(line)
    return [p for p in parts if p.strip()]


def buttons_for(action: EmployeeAction, language: str) -> list[Button]:
    choices = {approvals.PENDING: ("yes", "no"), approvals.UNKNOWN: ("done", "failed")}.get(action.status, ())
    labels = {"yes": "yes", "no": "no", "done": "was_done", "failed": "was_not"}
    return [
        Button(approvals.say(language, labels[c]), f"{c}:{action.id}:{action.digest[: approvals.MIN_DIGEST]}")
        for c in choices
    ]


class ChatService:
    def __init__(
        self, db: Database, store: TaskStore, messenger: Messenger, worker_id: str, runner: AgentRunner = run_routed
    ):
        self.db, self.store, self.messenger = db, store, messenger
        self.worker_id, self.runner = worker_id, runner
        self.scheduler = Scheduler(store.r, _no_dispatch)
        self.wake = asyncio.Event()  # a message to answer
        self.outgoing = asyncio.Event()  # an answer to send
        self.executing: set[asyncio.Task] = set()  # approved actions

    # Receiving

    async def receive(self, msg: Incoming) -> None:
        """Store the message, or handle the command. Only a known person's chat gets an answer; the
        exception is /start, which anybody may send to the bot."""
        if not msg.private:
            return
        command, _, argument = (msg.text or "").strip().partition(" ")
        if command == "/start":
            await self._start(msg, argument.strip())
            return
        async with self.db.session() as s:
            conversation = await self._conversation(s, msg)
            if conversation is None:
                return
            if msg.text is None:
                await self._say(msg, "text_only")
                return
            if command == "/new":
                conversation.session_id = conversation.context_tokens = None
                conversation.topic_from = utcnow()
                await s.commit()
                await self._say(msg, "new_topic")
                return
            insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
            await s.execute(
                insert(ChatMessage)
                .values(
                    conversation_id=conversation.id, direction="in", external_id=msg.external_id, text=msg.text,
                    attempts=0, created_at=utcnow(),
                )
                .on_conflict_do_nothing()  # delivered again after a crash
            )
            await s.commit()
        self.wake.set()

    async def press(self, press: Press) -> None:
        """A decision on an action, if whoever pressed may take it: the person whose conversation the
        action was proposed in, in that chat, while they have access."""
        match = PRESS.fullmatch(press.data)
        if not match or not press.private:
            return
        choice, action_id, digest = match.groups()
        async with self.db.session() as s:
            contact = await s.scalar(
                select(Contact)
                .join(Conversation, Conversation.contact_id == Contact.id)
                .join(EmployeeAction, EmployeeAction.conversation_id == Conversation.id)
                .where(
                    EmployeeAction.id == action_id,
                    Conversation.channel == self.messenger.name,
                    Conversation.chat_id == press.chat_id,
                    Conversation.active,
                    Contact.external_id == press.sender_id,
                    Contact.external.is_(False),
                )
            )
        if contact is None or not await self._chat_on(action_id):
            log.warning("chat: %s may not decide action %s", press.sender_id, action_id)
            await self.messenger.acknowledge(press, say(press.language, "not_yours"), close=False)
            return
        by = f"{contact.name} ({contact.channel}: {contact.external_id})"
        try:
            if choice == "yes":
                await approvals.approve(self.db, action_id, digest, by)
                key = "approved"
            elif choice == "no":
                await approvals.reject(self.db, action_id, by)
                key = "rejected"
            else:
                await approvals.resolve(self.db, action_id, "done" if choice == "done" else "failed", by)
                key = "resolved"
        except approvals.DecisionError as e:
            key = e.key
        if choice == "yes":  # also on a repeated press: the first may have died before it got here
            self._execute(action_id)
        self.outgoing.set()  # the outcome, if there is one already
        await self.messenger.acknowledge(press, say(press.language, key), close=True)

    async def _chat_on(self, action_id: str) -> bool:
        async with self.db.session() as s:
            action = await s.get_one(EmployeeAction, action_id)
            employee = await s.get_one(Employee, action.employee_id)
        return self.messenger.name in employee.chat_channels

    def _execute(self, action_id: str) -> None:
        async def run() -> None:
            try:
                await toolbox.execute(self.db, action_id)
            except Exception:
                log.exception("chat: action %s failed", action_id)  # approvals.sweep takes care of it
            self.outgoing.set()

        task = asyncio.create_task(run())
        self.executing.add(task)
        task.add_done_callback(self.executing.discard)

    async def finish_executing(self) -> None:
        """Let the actions being carried out end before the process does: cut short, their outcome
        would be unknown."""
        if self.executing:
            await asyncio.wait(self.executing, timeout=approvals.TOOL_TIMEOUT_SECONDS + 5)

    async def _conversation(self, s, msg: Incoming) -> Conversation | None:
        return await s.scalar(
            select(Conversation)
            .join(Contact, Contact.id == Conversation.contact_id)
            .where(
                Conversation.channel == self.messenger.name,
                Conversation.chat_id == msg.chat_id,
                Conversation.active,
                Contact.external_id == msg.sender_id,
            )
        )

    async def _start(self, msg: Incoming, code: str) -> None:
        employee_id = await self.store.r.getdel(_invite_key(code)) if code else None
        async with self.db.session() as s:
            employee = await s.get(Employee, employee_id) if employee_id else None
            if employee is None or not employee.active or self.messenger.name not in employee.chat_channels:
                current = await self._conversation(s, msg)
                if current is None:
                    await self._say(msg, "need_invite")
                    return
                # Pressed Start again, or the invite's message came twice.
                employee = await s.get_one(Employee, current.employee_id)
            else:
                await self._connect(s, msg, employee)
                await s.commit()
                log.info("chat: %s connected to employee %s", msg.sender_id, employee.slug)
            name = employee.name
        await self._say(msg, "hello", name=name)

    async def _connect(self, s, msg: Incoming, employee: Employee) -> None:
        channel = self.messenger.name
        contact = await s.scalar(
            select(Contact).where(
                Contact.project_id == employee.project_id,
                Contact.channel == channel,
                Contact.external_id == msg.sender_id,
            )
        )
        if contact is None:
            contact = Contact(id=new_id(), project_id=employee.project_id, channel=channel, external_id=msg.sender_id)
            s.add(contact)
        contact.name, contact.language = msg.sender_name, msg.language
        await s.flush()
        # One chat talks to one employee: the new invite replaces the old one.
        await s.execute(
            update(Conversation)
            .where(Conversation.channel == channel, Conversation.chat_id == msg.chat_id, Conversation.active)
            .values(active=False)
        )
        conversation = await s.scalar(
            select(Conversation).where(
                Conversation.employee_id == employee.id, Conversation.contact_id == contact.id
            )
        )
        if conversation is None:
            conversation = Conversation(employee_id=employee.id, contact_id=contact.id, channel=channel)
            s.add(conversation)
        conversation.chat_id, conversation.active = msg.chat_id, True
        await s.flush()
        # The buttons of the others no longer work here.
        others = select(Conversation.id).where(
            Conversation.channel == channel, Conversation.chat_id == msg.chat_id, Conversation.id != conversation.id
        )
        await approvals.withdraw(
            s, EmployeeAction.conversation_id.in_(others), reason="the chat moved to another employee"
        )

    async def _say(self, msg: Incoming, key: str, **values: str) -> None:
        """A reply of the bot itself: worth one attempt, not stored."""
        try:
            await self.messenger.send(msg.chat_id, say(msg.language, key, **values))
        except SendError as e:
            log.warning("chat: reply not sent: %s", e)

    # Answering

    async def waiting(self) -> list[str]:
        """Conversations with messages nobody has answered, the longest waiting first."""
        async with self.db.session() as s:
            rows = await s.scalars(
                select(ChatMessage.conversation_id)
                .join(Conversation, Conversation.id == ChatMessage.conversation_id)
                .where(_UNANSWERED, Conversation.active, Conversation.channel == self.messenger.name)
                .order_by(ChatMessage.id)
            )
            return list(dict.fromkeys(rows))

    async def answer(self, conversation_id: str) -> None:
        """One turn: the employee answers everything written since its last one."""
        async with self.db.session() as s:
            conversation = await s.get_one(Conversation, conversation_id)
            contact = await s.get_one(Contact, conversation.contact_id)
            employee = await s.get_one(Employee, conversation.employee_id)
            project = await s.get_one(Project, employee.project_id)
            messages = list(
                await s.scalars(
                    select(ChatMessage)
                    .where(ChatMessage.conversation_id == conversation_id, _UNANSWERED)
                    .order_by(ChatMessage.id)
                )
            )
            if not messages:
                return
            exhausted = messages[0].attempts >= MAX_ATTEMPTS
            for m in messages:
                m.attempts += 1
            await s.commit()
            spent = (await project_spending(s, project.id)).project if project.budget_usd is not None else 0.0
            allowance = await _allowance(s, messages)

        model = employee.model or settings.default_model
        left = None if project.budget_usd is None else project.budget_usd - spent
        refusal = None
        if exhausted:
            refusal = "failed"
        elif not employee.active:
            refusal = "inactive"
        elif self.messenger.name not in employee.chat_channels:
            refusal = "chat_off"
        elif left is not None and (left <= 0 or not reports_cost(model)):
            refusal = "budget"
        elif (await self.scheduler.capacity())[0] <= 0:
            refusal = "later"
        if refusal:
            await self._finish(conversation, messages, say(contact.language, refusal))
            return

        limit = settings.resume_max_context_tokens
        small = not limit or (conversation.context_tokens or 0) <= limit
        session = resumable(conversation.session_id, model) if small else None
        cap = min(v for v in (settings.chat_max_budget_usd, left, allowance) if v is not None)
        origin = ActionOrigin(
            conversation_id=conversation.id, step=messages[0].id, since=conversation.topic_from
        )
        cost = 0.0
        template = (settings.prompts_dir / "chat.md").read_text()
        brief = employees.Brief(self.store.r, template, employee, project.slug)
        async with self._typing(conversation.chat_id):
            while True:
                prompt = _new_messages(contact, messages)
                if session is None:
                    prompt = await self._opening(conversation, contact, employee, project, messages) + prompt
                else:
                    prompt = await brief.update(session) + prompt
                async with self.db.session() as s:
                    actions = await approvals.report(s, conversation_id=conversation.id)
                prompt += approvals.report_prompt(actions)
                spec = TaskCreate(
                    prompt=prompt,
                    employee=toolbox.reference(project.slug, employee, origin),
                    resume_session=session,
                    model=model,
                    max_turns=settings.chat_max_turns,
                    max_budget_usd=cap,
                    timeout_seconds=settings.chat_timeout_seconds,
                    metadata={"project": project.slug, "conversation_id": conversation.id},
                )
                task_id = await self.store.create(spec)
                await execute_task(task_id, self.store, self.worker_id, runner=self.runner)
                info = await self.store.get(task_id)
                limited = bool((await self.store.get_raw(task_id) or {}).get("rate_limited"))
                cost += (info.cost_usd if info else None) or 0.0
                cap -= cost
                broken = (FailureReason.model_error, FailureReason.crashed)
                if session and info and info.failure_reason in broken and cap > 0 and not limited:
                    # Its session may be gone (another host, a recreated container): start over.
                    log.warning("chat %s: session not resumed, starting a new one: %s", conversation.id, info.error)
                    session = None
                    continue
                break

        text = (info.result or "").strip() if info and info.status == TaskStatus.succeeded else ""
        if not text:
            log.warning("chat %s: no answer from task %s: %s", conversation.id, task_id, info and info.error)
            text, told = say(contact.language, "later" if limited else "failed"), None
        else:
            told = {a.id: a.status for a in actions}
            if info.session_id:
                await brief.told(info.session_id)
        await self._finish(conversation, messages, text, task_id=task_id, info=info, cost=cost, told=told)

    async def _finish(
        self,
        before: Conversation,
        messages: Sequence[ChatMessage],
        text: str,
        task_id: str | None = None,
        info: TaskInfo | None = None,
        cost: float | None = None,
        told: dict[str, str] | None = None,
    ) -> None:
        """Store the answer and the cards of the actions proposed with it. `told`: the status of
        each action as the employee read it in its prompt; None if it gave no answer, and then what it had
        proposed by that point is taken back unseen."""
        now = utcnow()
        async with self.db.session() as s:
            conversation = await s.get_one(Conversation, before.id, with_for_update=True)
            await s.execute(
                update(ChatMessage).where(ChatMessage.id.in_([m.id for m in messages])).values(handled_at=now)
            )
            for i, part in enumerate(split(text, self.messenger.max_text)):
                s.add(
                    ChatMessage(
                        conversation_id=conversation.id, direction="out", text=part, task_id=task_id,
                        cost_usd=cost if i == 0 else None, next_attempt_at=now, created_at=now,
                    )
                )
            unseen = (EmployeeAction.conversation_id == conversation.id) & EmployeeAction.seen_status.is_(None)
            if told is None:
                await approvals.withdraw(s, unseen, reason="the employee didn't finish its answer")
            else:
                await self._show_actions(s, conversation, unseen, told)
            # Not if the person started a new topic meanwhile: this session belongs to the old one.
            if info and info.session_id and conversation.topic_from == before.topic_from:
                conversation.session_id, conversation.context_tokens = info.session_id, info.context_tokens
            await s.commit()
        self.outgoing.set()

    async def _show_actions(self, s, conversation: Conversation, unseen, told: dict[str, str]) -> None:
        """Cards of the actions that have had none, with the buttons under the last part of each."""
        contact = await s.get_one(Contact, conversation.contact_id)
        now = utcnow()
        new = await s.scalars(
            select(EmployeeAction)
            .where(unseen, EmployeeAction.status == approvals.PENDING)
            .order_by(EmployeeAction.created_at)
        )
        for action in list(new):
            parts = pack(approvals.card(action, contact.language), self.messenger.max_text)
            for part in parts:
                s.add(
                    ChatMessage(
                        conversation_id=conversation.id, direction="out", text=part, action_id=action.id,
                        buttons=part is parts[-1], next_attempt_at=now, created_at=now,
                    )
                )
            told = {**told, action.id: action.status}
        for action_id, status in told.items():
            await s.execute(
                update(EmployeeAction)
                .where(EmployeeAction.id == action_id)
                .values(seen_status=status)
                .execution_options(synchronize_session=False)
            )

    async def _opening(
        self,
        conversation: Conversation,
        contact: Contact,
        employee: Employee,
        project: Project,
        messages: Sequence[ChatMessage],
    ) -> str:
        """What a new session has to know: the role, the memory and the conversation so far."""
        template = (settings.prompts_dir / "chat.md").read_text()
        prompt = employees.render_prompt(template, employee, project.slug)
        async with self.db.session() as s:
            prompt += await memory.render(s, project.id, employee.id)
            query = select(ChatMessage).where(
                ChatMessage.conversation_id == conversation.id, ChatMessage.id < messages[0].id
            )
            if conversation.topic_from:
                query = query.where(ChatMessage.created_at >= conversation.topic_from)
            earlier = list(await s.scalars(query.order_by(ChatMessage.id.desc()).limit(HISTORY_MESSAGES)))
        lines: list[str] = []
        size = 0
        for m in earlier:  # the newest first, as many as fit
            if m.direction == "in":
                author = "Your schedule" if _scheduled(m) else _name(contact)
            else:
                author = "The harness, about your action" if m.action_id else "You"
            line = f"{author}: {m.text}"
            size += len(line)
            if size > HISTORY_LIMIT:
                break
            lines.append(line)
        if lines:
            history = "\n\n".join(reversed(lines))
            prompt += f"\n<conversation_so_far>\n{history}\n</conversation_so_far>\n"
        return prompt + "\n"

    @contextlib.asynccontextmanager
    async def _typing(self, chat_id: str):
        async def show() -> None:
            while True:
                with contextlib.suppress(Exception):  # a nicety: the answer doesn't depend on it
                    await self.messenger.typing(chat_id)
                await asyncio.sleep(TYPING_SECONDS)

        task = asyncio.create_task(show())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # Sending

    async def deliver(self) -> int:
        """Send the answers that are due, in order within a chat; how many were accepted. At least
        once: a crash between sending and noting it sends the message again."""
        async with self.db.session() as s:
            rows = (
                await s.execute(
                    select(ChatMessage, Conversation.chat_id, Contact.language, EmployeeAction)
                    .join(Conversation, Conversation.id == ChatMessage.conversation_id)
                    .join(Contact, Contact.id == Conversation.contact_id)
                    .outerjoin(EmployeeAction, EmployeeAction.id == ChatMessage.action_id)
                    .where(
                        ChatMessage.direction == "out",
                        ChatMessage.next_attempt_at.is_not(None),
                        Conversation.active,
                        Conversation.channel == self.messenger.name,
                    )
                    .order_by(ChatMessage.id)
                )
            ).all()
        held: set[str] = set()  # chats whose earlier message is still to be sent
        sent = 0
        for message, chat_id, language, action in rows:
            if message.conversation_id in held:
                continue
            if aware(message.next_attempt_at) > utcnow():
                held.add(message.conversation_id)
                continue
            values: dict = {"attempts": message.attempts + 1, "next_attempt_at": None}
            try:
                buttons = buttons_for(action, language) if action and message.buttons else []
                await self.messenger.send(chat_id, message.text, buttons)
                values |= {"handled_at": utcnow(), "error": None}
                sent += 1
            except SendError as e:
                values["error"] = str(e)[:200]
                log.warning("chat %s: answer not sent: %s", message.conversation_id, e)
                if not e.permanent and message.attempts < len(RETRY_DELAYS):
                    delay = max(RETRY_DELAYS[message.attempts], e.retry_after or 0)
                    values["next_attempt_at"] = utcnow() + timedelta(seconds=delay)
                    held.add(message.conversation_id)
            async with self.db.session() as s:
                await s.execute(update(ChatMessage).where(ChatMessage.id == message.id).values(**values))
                await s.commit()
        return sent

    # The process's loops

    async def answer_loop(self) -> None:
        """Up to `chat_max_agents` turns at once, one per conversation."""
        busy: dict[str, asyncio.Task] = {}

        async def turn(conversation_id: str) -> None:
            try:
                await self.answer(conversation_id)
            except Exception:
                log.exception("chat %s: turn failed", conversation_id)
                await asyncio.sleep(1)  # its message is still waiting: don't spin
            finally:
                busy.pop(conversation_id, None)
                self.wake.set()  # more may have been written meanwhile

        try:
            while True:
                self.wake.clear()
                try:
                    waiting = await self.waiting()
                except Exception:
                    log.exception("chat: looking for messages failed")
                    waiting = []
                for conversation_id in waiting:
                    if len(busy) >= settings.chat_max_agents:
                        break
                    if conversation_id not in busy:
                        busy[conversation_id] = asyncio.create_task(turn(conversation_id))
                await _wait(self.wake, 10)
        finally:
            tasks = list(busy.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def deliver_loop(self) -> None:
        while True:
            self.outgoing.clear()
            try:
                await self.deliver()
            except Exception:
                log.exception("chat: sending failed")
            await _wait(self.outgoing, 5)  # retries become due without an event

    async def receive_loop(self) -> None:
        while True:
            try:
                incoming = await self.messenger.receive()
            except Exception as e:
                # Of others only the type: their text may hold the URL, and the URL the token.
                log.warning("chat: receiving failed: %s", e if isinstance(e, MessengerError) else type(e).__name__)
                await asyncio.sleep(5)
                continue
            for msg in incoming:
                await self._store(msg)

    async def _store(self, msg: Incoming | Press) -> None:
        """The next `receive` confirms the message, so it must be stored by then. If that can't be
        done the process ends unconfirmed, and gets the message again after its restart."""

        async def handle() -> None:
            await (self.press(msg) if isinstance(msg, Press) else self.receive(msg))

        for delay in (1, 5, 15, 30):
            try:
                return await handle()
            except Exception:
                log.exception("chat: storing a message failed, trying again")
                await asyncio.sleep(delay)
        await handle()


_UNANSWERED = (ChatMessage.direction == "in") & ChatMessage.handled_at.is_(None)


async def _wait(event: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await event.wait()


async def _no_dispatch(item_id: str, version: int) -> None:
    raise RuntimeError("the chat process dispatches no steps")


def _name(contact: Contact) -> str:
    return contact.name.replace("<", "").replace(">", "").replace('"', "")


def _new_messages(contact: Contact, messages: Sequence[ChatMessage]) -> str:
    # In tags, so that a text beginning with "/" isn't taken for a command of Claude Code.
    def wrap(m: ChatMessage) -> str:
        at = f'at="{aware(m.created_at):%Y-%m-%d %H:%M} UTC"'
        if _scheduled(m):
            return (
                f"<scheduled_task {at}>\n{m.text}\n</scheduled_task>\n"
                "(Your colleagues set this up on a schedule. "
                f"{_name(contact)} did not just write it, but reads your answer.)"
            )
        return f'<message from="{_name(contact)}" {at}>\n{m.text}\n</message>'

    return "\n".join(wrap(m) for m in messages)


def _scheduled(message: ChatMessage) -> bool:
    return (message.external_id or "").startswith(MESSAGE_PREFIX)


async def _allowance(s, messages: Sequence[ChatMessage]) -> float | None:
    """What the schedules behind a turn let it cost; None if a person wrote as well."""
    if not all(_scheduled(m) for m in messages):
        return None
    ids = {(m.external_id or "").split(":")[1] for m in messages}
    budgets = list(await s.scalars(select(Schedule.budget_usd).where(Schedule.id.in_(ids))))
    return sum(budgets) if budgets else None
