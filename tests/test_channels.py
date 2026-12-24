import json
import logging

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app import notify
from app.channels import describe, load, telegram, whatsapp
from app.config import settings
from app.db import WebhookDelivery
from tests.test_notify import SECRET, cancelled_story, deliveries, make_due

ALL = ["waiting", "succeeded", "failed", "cancelled"]


def event(type="item.waiting", *, title="Add greeting", question="Merge the PR?\n\n\tThen answer."):
    waiting = type == "item.waiting"
    return {
        "type": type,
        "data": {
            "project": {"id": "p", "slug": "app", "repo": "acme/app"},
            "item": {"id": "i", "title": title, "pr_url": "https://gh/pull/1"},
            "from_state": "implement",
            "verdict": "error",
            "request": {"id": "r", "question": question, "options": ["merged", "rework"]} if waiting else None,
        },
    }


def whatsapp_channel(**kw):
    kw = {"token": "wa-t0ken", "phone_number_id": "1234", "recipients": ["+49 170 1234567"], "events": ALL} | kw
    return whatsapp.WhatsApp(whatsapp.WhatsAppSettings(_env_file=None, **kw))


def telegram_channel(**kw):
    kw = {"token": "1:tg-t0ken", "chat_ids": [-42], "events": ALL} | kw
    return telegram.Telegram(telegram.TelegramSettings(_env_file=None, **kw))


async def send(channel, payload, response=None):
    """What one `send` returned, and the request it made."""
    seen = []

    def handle(request):
        seen.append(request)
        return response or httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        error = await channel.send(client, channel.recipients[0], "d1", payload)
    return error, seen[0]


async def test_whatsapp_sends_the_template():
    error, request = await send(whatsapp_channel(), event())

    assert error is None
    assert str(request.url) == "https://graph.facebook.com/v26.0/1234/messages"
    assert request.headers["authorization"] == "Bearer wa-t0ken"
    body = json.loads(request.content)
    assert body["to"] == "491701234567" and body["type"] == "template"
    assert body["template"]["name"] == "agent_harness_update" and body["template"]["language"] == {"code": "en"}
    [component] = body["template"]["components"]
    assert [p["text"] for p in component["parameters"]] == [
        "Needs your decision", "app", "Add greeting",
        "Merge the PR? Then answer. Options: merged, rework. https://gh/pull/1",
    ]


async def test_whatsapp_parameters_fit_the_template():
    _, request = await send(whatsapp_channel(), event(title=" \n", question="long " * 1000))

    texts = [p["text"] for p in json.loads(request.content)["template"]["components"][0]["parameters"]]
    assert texts[2] == "-"
    assert sum(map(len, texts)) < 900


@pytest.mark.parametrize("response, expected", [
    (httpx.Response(400, json={"error": {"code": 132001, "message": "secret"}}), "HTTP 400, code 132001"),
    (httpx.Response(502, text="<html>"), "HTTP 502"),
    (httpx.Response(500, json=["odd"]), "HTTP 500"),
])
async def test_whatsapp_reports_the_error_code(response, expected):
    error, _ = await send(whatsapp_channel(), event(), response)
    assert error == expected


async def test_telegram_sends_plain_text():
    error, request = await send(telegram_channel(), event("item.failed", title="<b>*x*"))

    assert error is None
    assert str(request.url) == "https://api.telegram.org/bot1:tg-t0ken/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == "-42" and "parse_mode" not in body
    assert body["text"] == "Failed: <b>*x*\nProject: app\n\nStopped in implement (error).\nhttps://gh/pull/1"

    _, request = await send(telegram_channel(), event(question="long " * 1000))
    assert len(json.loads(request.content)["text"]) == telegram.MAX_TEXT


@pytest.mark.parametrize("type", ["item.waiting", "item.succeeded", "item.failed", "item.cancelled"])
def test_every_event_has_words(type):
    assert describe(event(type)).status


async def test_each_recipient_is_retried_on_its_own(db, store, origin, monkeypatch, caplog):
    monkeypatch.setattr(settings, "notify_webhook_url", "https://hooks.example/x")
    monkeypatch.setattr(settings, "notify_webhook_secret", SECRET)
    monkeypatch.setattr(notify, "plugins", [whatsapp_channel(recipients=["+491701234567", "+491701234568"]),
                                            telegram_channel()])
    await cancelled_story(db, store, origin)
    assert len(await deliveries(db)) == 4

    seen, broken = [], True

    def handle(request):
        to = json.loads(request.content).get("to", request.url.host)
        seen.append(to)
        return httpx.Response(500 if broken and to == "491701234568" else 200)

    caplog.set_level(logging.INFO)
    transport = httpx.MockTransport(handle)
    assert await notify.deliver(db, transport) == 3
    broken = False
    seen.clear()
    await make_due(db)
    assert await notify.deliver(db, transport) == 1
    assert seen == ["491701234568"]
    assert "t0ken" not in caplog.text and "491701234568" not in caplog.text


async def test_only_the_events_a_channel_wants(db, store, origin, monkeypatch):
    monkeypatch.setattr(notify, "plugins", [telegram_channel(events=["failed"])])
    await cancelled_story(db, store, origin)
    assert await deliveries(db) == []


async def test_a_removed_recipient_gets_nothing(db, store, origin, monkeypatch):
    monkeypatch.setattr(notify, "plugins", [telegram_channel(chat_ids=[1, 2])])
    await cancelled_story(db, store, origin)
    monkeypatch.setattr(notify, "plugins", [telegram_channel(chat_ids=[2])])

    assert await notify.deliver(db, httpx.MockTransport(lambda _: httpx.Response(200))) == 1
    async with db.session() as s:
        [sent] = await s.scalars(select(WebhookDelivery).where(WebhookDelivery.delivered_at.is_not(None)))
    assert sent.recipient == "2"


async def test_a_faulty_plugin_does_not_hold_up_the_others(db, store, origin, monkeypatch):
    class Faulty:
        name, events, recipients, secret_env = "faulty", ALL, ("x",), ()

        async def send(self, client, recipient, delivery_id, payload):
            raise RuntimeError("t0ken")

    monkeypatch.setattr(notify, "plugins", [Faulty(), telegram_channel()])
    await cancelled_story(db, store, origin)

    assert await notify.deliver(db, httpx.MockTransport(lambda _: httpx.Response(200))) == 1
    assert {d.channel: d.last_error for d in await deliveries(db)} == {"faulty": "RuntimeError", "telegram": None}


def test_load_reads_the_environment_and_dotted_names(monkeypatch):
    monkeypatch.setenv("HARNESS_WHATSAPP_TOKEN", "t")
    monkeypatch.setenv("HARNESS_WHATSAPP_PHONE_NUMBER_ID", "1")
    monkeypatch.setenv("HARNESS_WHATSAPP_RECIPIENTS", '["+491701234567"]')
    [channel] = load(["app.channels.whatsapp"])
    assert channel.recipients == ["491701234567"] and "cancelled" not in channel.events
    with pytest.raises(ValueError, match="unique"):
        load(["whatsapp", "app.channels.whatsapp"])
    with pytest.raises(ModuleNotFoundError):
        load(["pigeon"])


@pytest.mark.parametrize("bad", [
    {"recipients": []}, {"recipients": ["0170 1234567"]}, {"phone_number_id": "+49 1"}, {"events": ["merged"]},
])
def test_whatsapp_settings_are_checked(bad):
    with pytest.raises(ValidationError) as e:
        whatsapp_channel(**bad)
    assert "t0ken" not in str(e.value)
