"""Chats: colleagues write to virtual employees in a messenger and get the answers there.

`python -m app.chat` is a process of its own: it takes messages from the messenger, runs the
employee's agent for each and sends the answer. It doesn't use Celery or the scheduler's slots, so
a chat never waits behind stories; the scheduler's pause and subscription limits hold for it too.

  service.py    what happens to a message, whatever messenger it came through
  telegram.py   the Telegram bot
  api.py        invites, and reading or closing conversations

A person gets in only with an invite (one-time code), which ties their chat to one employee.
Messages of anybody else are dropped. The messenger's update is confirmed only after the message is
stored, and a message counts as handled only together with its answer, so a crash loses neither.
Employees' tools only read, so running a cut turn again is harmless.

Unlike notification channels (app/channels/), which only send, a Messenger also receives.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Incoming:
    external_id: str  # the same if the messenger delivers the message again
    chat_id: str
    sender_id: str
    sender_name: str
    language: str  # code the person's app uses, e.g. "ru"; "" if unknown
    text: str | None  # None: something other than text
    private: bool  # a chat with this person alone


class MessengerError(Exception):
    """The messenger refused a call. The text is logged, so no secrets in it."""


class SendError(Exception):
    """A message was not accepted. The text is stored and logged, so no secrets in it."""

    def __init__(self, reason: str, *, permanent: bool = False, retry_after: float | None = None):
        super().__init__(reason)
        self.permanent, self.retry_after = permanent, retry_after


class Messenger(Protocol):
    name: str  # stored with contacts and conversations
    max_text: int  # characters (UTF-16 units) one message may have

    async def receive(self) -> Sequence[Incoming]:
        """The next messages, waiting for them a while. The call after it confirms them."""
        ...

    async def send(self, chat_id: str, text: str) -> None: ...

    async def typing(self, chat_id: str) -> None: ...

    def invite_url(self, code: str) -> str | None: ...
