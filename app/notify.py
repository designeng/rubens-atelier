"""Outgoing webhook: tell another system that a story waits for a person or has finished.

`record` adds the event to the transaction that moves the item (see Engine._enter), so an event
exists exactly when its transition does. `deliver` (beat) sends what is due and retries failures.
Delivery is at least once and unordered: receivers drop repeats by `webhook-id` and order an
item's events by `item.version`.

Requests are signed as in Standard Webhooks (https://www.standardwebhooks.com), whose libraries
verify them: `webhook-signature` is `v1,` + base64 HMAC-SHA256 of `{id}.{timestamp}.{body}`.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings, webhook_key
from .db import Database, HumanRequest, Project, WebhookDelivery, WorkItem, new_id, utcnow
from .workflow import State

log = logging.getLogger(__name__)

# Seconds to the next attempt after each one; the attempt after the last delay is the final one.
RETRY_DELAYS = (30, 120, 600, 3600, 3 * 3600, 6 * 3600, 12 * 3600)
# Whole request, not per read. Below the first delay, so an attempt is over before the next is due.
TIMEOUT_SECONDS = 10
BATCH = 20
KEEP = timedelta(days=7)  # delivered and given-up events


async def record(
    s: AsyncSession,
    item: WorkItem,
    st: State,
    *,
    state: str,
    version: int,
    from_state: str | None,
    verdict: str | None,
    actor: str,
    request: HumanRequest | None,
) -> None:
    """Add the event for `item` entering `state`, if it is one to report. The caller commits."""
    if not settings.notify_webhook_url:
        return
    event = "waiting" if request else st.terminal
    if event is None:
        return
    project = await s.get_one(Project, item.project_id)
    now = utcnow()
    payload: dict[str, Any] = {
        "type": f"item.{event}",  # item.waiting | item.succeeded | item.failed | item.cancelled
        "timestamp": now.isoformat(),
        "data": {
            "project": {"id": project.id, "slug": project.slug, "repo": project.repo},
            "item": {
                "id": item.id,
                "kind": item.kind,
                "title": item.title,
                "state": state,
                "version": version,
                "pr_url": item.pr_url,
            },
            "from_state": from_state,
            "verdict": verdict,
            "actor": actor,
            "request": request and {"id": request.id, "question": request.question, "options": request.options},
        },
    }
    s.add(WebhookDelivery(id=new_id(), payload=payload, created_at=now, next_attempt_at=now))


def sign(secret: str, delivery_id: str, timestamp: int, body: bytes) -> str:
    digest = hmac.new(webhook_key(secret), f"{delivery_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


async def deliver(db: Database, transport: httpx.AsyncBaseTransport | None = None) -> int:
    """Send the events that are due, at most BATCH; how many the receiver accepted."""
    if not settings.notify_webhook_url:
        return 0
    async with db.session() as s:
        await s.execute(
            delete(WebhookDelivery)
            .where(WebhookDelivery.next_attempt_at.is_(None), WebhookDelivery.created_at < utcnow() - KEEP)
            .execution_options(synchronize_session=False)
        )
        await s.commit()
        due = (await s.scalars(
            select(WebhookDelivery)
            .where(WebhookDelivery.next_attempt_at <= utcnow())
            .order_by(WebhookDelivery.next_attempt_at)
            .limit(BATCH)
        )).all()
        claimed = [d for d in due if await _claim(s, d)]
    if not claimed:
        return 0
    async with httpx.AsyncClient(transport=transport) as client:
        errors = await asyncio.gather(*(_send(client, d) for d in claimed))
    async with db.session() as s:
        for d, error in zip(claimed, errors, strict=True):
            done = {"last_error": error} if error else {
                "last_error": None, "delivered_at": utcnow(), "next_attempt_at": None
            }
            await s.execute(update(WebhookDelivery).where(WebhookDelivery.id == d.id).values(**done))
            if error:
                final = d.attempts >= len(RETRY_DELAYS)
                log.warning(
                    "webhook %s (%s), attempt %d: %s%s",
                    d.id, d.payload["type"], d.attempts + 1, error, ", giving up" if final else "",
                )
        await s.commit()
    return errors.count(None)


async def _claim(s: AsyncSession, d: WebhookDelivery) -> bool:
    """Book the attempt and the one after it before sending: overlapping runs don't send the same
    event twice, and one whose worker dies mid-request is simply retried."""
    delay = RETRY_DELAYS[d.attempts] if d.attempts < len(RETRY_DELAYS) else None
    res = await s.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.id == d.id, WebhookDelivery.attempts == d.attempts)
        .values(
            attempts=d.attempts + 1,
            next_attempt_at=None if delay is None else utcnow() + timedelta(seconds=delay),
        )
        .execution_options(synchronize_session=False)
    )
    await s.commit()
    return res.rowcount == 1  # type: ignore[attr-defined]


async def _send(client: httpx.AsyncClient, d: WebhookDelivery) -> str | None:
    """None if the receiver answered 2xx, else what went wrong. Never the URL: it may hold a token."""
    body = json.dumps(d.payload, ensure_ascii=False).encode()
    timestamp = int(time.time())
    headers = {
        "content-type": "application/json",
        "webhook-id": d.id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sign(settings.notify_webhook_secret, d.id, timestamp, body),
    }
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async with client.stream("POST", settings.notify_webhook_url, content=body, headers=headers) as r:
                return None if r.is_success else f"HTTP {r.status_code}"
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as e:
        return type(e).__name__
