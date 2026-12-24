"""Notification channels: plugins that take the outbox's events (see app/notify.py) to people.

A plugin is a module with a `create()` function that returns a Channel. HARNESS_NOTIFY_CHANNELS
lists the ones to use: a bare name is a module of this package (`whatsapp`), a dotted one any
importable module (`acme_harness.sms`). A plugin reads its own settings and `create()` raises if
they are incomplete, so a misconfigured channel stops the services at startup, not at the first event.

The outbox does the rest: which events are due, retries, one delivery per recipient.
"""

import importlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

Event = Literal["waiting", "succeeded", "failed", "cancelled"]
# What a person wants to hear about by default; a cancellation is their own doing.
DEFAULT_EVENTS: list[Event] = ["waiting", "succeeded", "failed"]


class Channel(Protocol):
    name: str  # stored with each delivery (up to 40 characters): renaming orphans the pending ones
    events: Sequence[str]
    recipients: Sequence[str]  # each gets its own delivery, retried on its own
    secret_env: Sequence[str]  # variables to drop from the environment agents' processes inherit

    async def send(
        self, client: httpx.AsyncClient, recipient: str, delivery_id: str, payload: dict[str, Any]
    ) -> str | None:
        """One attempt: None if accepted, else a short reason. It is logged and stored, so no
        secrets in it. An exception is a failed attempt too; the caller limits the time."""
        ...


def load(names: Iterable[str]) -> list[Channel]:
    channels: list[Channel] = []
    for name in names:
        module = importlib.import_module(name if "." in name else f"{__name__}.{name}")
        channels.append(module.create())
    taken = ["webhook", *(c.name for c in channels)]
    if len(set(taken)) != len(taken):
        raise ValueError(f"HARNESS_NOTIFY_CHANNELS: channel names must be unique, got {taken}")
    return channels


@dataclass(frozen=True)
class Message:
    """An event in words, for channels that write to people."""

    status: str
    project: str
    title: str
    details: str


_STATUS = {
    "item.waiting": "Needs your decision",
    "item.succeeded": "Done",
    "item.failed": "Failed",
    "item.cancelled": "Cancelled",
}


def describe(payload: dict[str, Any]) -> Message:
    data = payload["data"]
    item, request = data["item"], data["request"]
    details = []
    if request:
        details.append(request["question"])
        if request["options"]:
            details.append(f"Options: {', '.join(request['options'])}.")
    elif payload["type"] == "item.failed":
        details.append(f"Stopped in {data['from_state']} ({data['verdict']}).")
    if item["pr_url"]:
        details.append(item["pr_url"])
    return Message(
        status=_STATUS[payload["type"]],
        project=data["project"]["slug"],
        title=item["title"],
        details="\n".join(details),
    )


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
