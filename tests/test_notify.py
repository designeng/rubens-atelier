import base64
import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from app import notify
from app.config import Settings, settings
from app.db import WebhookDelivery, utcnow
from tests.test_engine import Factory, CIGitHub, ScriptedRunner

KEY = b"0123456789abcdef0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(KEY).decode()


@pytest.fixture(autouse=True)
def _webhook(monkeypatch):
    monkeypatch.setattr(settings, "notify_webhook_url", "https://hooks.example/t0ken")
    monkeypatch.setattr(settings, "notify_webhook_secret", SECRET)


class Receiver:
    """Answers each request with the next of `answers` (the last one repeats)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)


async def deliveries(db) -> list[WebhookDelivery]:
    async with db.session() as s:
        return list(await s.scalars(select(WebhookDelivery).order_by(WebhookDelivery.created_at)))


async def make_due(db):
    async with db.session() as s:
        await s.execute(
            update(WebhookDelivery).where(WebhookDelivery.next_attempt_at.is_not(None)).values(next_attempt_at=utcnow())
        )
        await s.commit()


async def cancelled_story(db, store, origin) -> str:
    f = Factory(db, store, CIGitHub(origin), ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.engine.cancel(item_id)
    return item_id


async def test_a_story_reports_waiting_and_success_only(db, store, origin):
    f = Factory(db, store, CIGitHub(origin), ScriptedRunner())
    item_id = await f.new_item()
    await f.engine.start(item_id)
    await f.drain()

    [waiting] = await deliveries(db)
    request, item = await f.open_request(item_id), await f.item(item_id)
    assert request is not None
    assert waiting.payload["type"] == "item.waiting"
    data = waiting.payload["data"]
    assert data["project"]["repo"] == "acme/app"
    assert data["item"] == {
        "id": item_id, "kind": "story", "title": "Add greeting", "state": "awaiting_merge",
        "version": item.version, "pr_url": item.pr_url,
    }
    assert item.pr_url
    assert data["request"] == {"id": request.id, "question": request.question, "options": request.options}

    await f.engine.answer(request.id, "merged")
    await f.drain()

    last = (await deliveries(db))[-1].payload
    assert last["type"] == "item.succeeded" and last["data"]["request"] is None
    assert last["data"]["item"]["version"] > item.version
    assert len(await deliveries(db)) == 2


async def test_nothing_is_recorded_or_sent_without_a_url(db, store, origin, monkeypatch):
    monkeypatch.setattr(settings, "notify_webhook_url", "")
    await cancelled_story(db, store, origin)

    assert await deliveries(db) == []
    assert await notify.deliver(db) == 0


async def test_a_delivery_is_signed_and_sent_once(db, store, origin):
    item_id = await cancelled_story(db, store, origin)
    receiver = Receiver(204)

    assert await notify.deliver(db, receiver.transport) == 1
    await make_due(db)
    assert await notify.deliver(db, receiver.transport) == 0

    [request] = receiver.requests
    [row] = await deliveries(db)
    assert row.delivered_at is not None and row.next_attempt_at is None and row.last_error is None
    assert str(request.url) == settings.notify_webhook_url
    assert json.loads(request.content)["data"]["item"]["id"] == item_id
    assert request.headers["webhook-id"] == row.id
    signed = f"{row.id}.{request.headers['webhook-timestamp']}.".encode() + request.content
    expected = base64.b64encode(hmac.new(KEY, signed, hashlib.sha256).digest()).decode()
    assert request.headers["webhook-signature"] == f"v1,{expected}"


def test_signature_matches_the_standard_webhooks_example():
    # The vector of the Standard Webhooks / Svix documentation.
    signature = notify.sign(
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}'
    )
    assert signature == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


@pytest.mark.parametrize("failure", [500, 302, httpx.ConnectError("no route to https://hooks.example/t0ken")])
async def test_a_failure_is_retried_with_the_same_id(db, store, origin, failure):
    await cancelled_story(db, store, origin)
    receiver = Receiver(failure, 200)

    assert await notify.deliver(db, receiver.transport) == 0
    [row] = await deliveries(db)
    assert row.attempts == 1 and row.next_attempt_at is not None and row.delivered_at is None
    assert row.last_error and "t0ken" not in row.last_error
    assert await notify.deliver(db, receiver.transport) == 0  # not due yet
    assert len(receiver.requests) == 1

    await make_due(db)
    assert await notify.deliver(db, receiver.transport) == 1
    first, second = receiver.requests
    assert first.headers["webhook-id"] == second.headers["webhook-id"] and first.content == second.content


async def test_gives_up_after_the_last_delay_and_forgets_old_events(db, store, origin):
    await cancelled_story(db, store, origin)
    receiver = Receiver(500)
    for _ in range(len(notify.RETRY_DELAYS) + 3):
        await notify.deliver(db, receiver.transport)
        await make_due(db)

    assert len(receiver.requests) == len(notify.RETRY_DELAYS) + 1
    [row] = await deliveries(db)
    assert row.next_attempt_at is None and row.delivered_at is None and row.last_error == "HTTP 500"

    async with db.session() as s:
        await s.execute(update(WebhookDelivery).values(created_at=utcnow() - notify.KEEP - timedelta(hours=1)))
        await s.commit()
    await notify.deliver(db, receiver.transport)
    assert await deliveries(db) == []


async def test_an_event_claimed_by_another_run_is_not_sent(db, store, origin):
    await cancelled_story(db, store, origin)
    [row] = await deliveries(db)
    async with db.session() as first, db.session() as second:
        assert await notify._claim(first, row)
        assert not await notify._claim(second, row)


@pytest.mark.parametrize("secret", ["", "whsec_", "not base64!"])
def test_a_url_needs_a_base64_secret(secret):
    with pytest.raises(ValidationError, match="HARNESS_NOTIFY_WEBHOOK_SECRET") as e:
        Settings(_env_file=None, notify_webhook_url="https://hooks.example/t0ken", notify_webhook_secret=secret)
    assert "t0ken" not in str(e.value)
