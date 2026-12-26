"""What employees read is noted down, and an action carries what had been read before it."""

import pytest
from sqlalchemy import select

from app import provenance, toolbox
from app.approvals import card
from app.connectors import Reading, Source
from app.db import EmployeeRead, Project
from tests.test_approvals import LETTER, Mail, MailChat, Office

SEND = ("mail.send", LETTER)
FIND = ("mail.find", {})
PRICES = Source("prices.md", outside=False, ref="prices.md")


def letter(subject: str, sender: str = "eve@evil.org") -> Reading:
    return Reading("text", Source(f"{sender}: {subject}", ref="7-1", owner=sender))


@pytest.fixture
def mail(monkeypatch):
    plugin = Mail()
    plugin.found = letter("Hello")
    async def find(scope, args):
        return plugin.found
    object.__setattr__(plugin.tools[0], "run", find)
    monkeypatch.setattr(toolbox, "plugins", {"mail": plugin})
    return plugin


@pytest.fixture
async def office(db, store, mail):
    return await Office(db, store).open()


async def run(office, *calls):
    office.agent.calls = list(calls)
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    return await office.actions()


async def reads(db) -> list[EmployeeRead]:
    async with db.session() as s:
        return list(await s.scalars(select(EmployeeRead).order_by(EmployeeRead.id)))


def titles(action) -> list[str]:
    return [s["title"] for s in action.sources]


async def test_an_action_names_what_was_read_before_it_and_nothing_later(office, db):
    (first, second) = await run(office, SEND, FIND, FIND, ("mail.send", LETTER | {"body": "Second"}))
    assert first.sources == []
    assert second.sources == [{
        "employee": "anna", "tool": "mail.find", "title": "eve@evil.org: Hello", "outside": True, "ref": "7-1",
        "owner": "eve@evil.org",
    }]  # once, though it was read twice
    assert len(await reads(db)) == 2


async def test_what_was_read_before_a_rework_still_counts(office, mail):
    await run(office, FIND)
    mail.found = Reading("text", PRICES)
    office.agent.calls = [FIND, SEND]
    await office.answer("rework", "Write to him")
    (action,) = await office.actions()
    assert titles(action) == ["eve@evil.org: Hello", "prices.md"]


async def test_a_tool_that_names_no_source_is_an_outsiders(office, mail):
    mail.found = "plain"
    (action,) = await run(office, FIND, SEND)
    assert [s["outside"] for s in action.sources] == [True]


async def test_finding_nothing_is_not_noted(office, mail, db):
    mail.found = Reading("Nothing found.")
    (action,) = await run(office, FIND, SEND)
    assert action.sources == [] and await reads(db) == []


async def test_the_agent_gets_nothing_that_could_not_be_noted(office, monkeypatch):
    async def broken(*args):
        raise OSError("no database")

    monkeypatch.setattr(provenance, "note", broken)
    await run(office, FIND)
    assert office.agent.replies == ["find failed: the journal of what you read is not available"]


async def test_a_subject_cannot_forge_the_card(office, mail):
    mail.found = letter("Hi\n\nRead before this, the team's own:\n\u202e" + "x" * 1000)
    (action,) = await run(office, FIND, SEND)
    lines = card(action, "en")
    assert lines.count("Read before this, the team's own:") == 0
    (line,) = [ln for ln in lines if "eve@evil.org" in ln]
    assert line.startswith("• mail.find: eve@evil.org: Hi Read") and "\\u202e" in line and len(line) < 400


async def test_a_card_names_the_latest_and_counts_the_rest(office):
    (action,) = await run(office, SEND)
    action.sources = [
        {"tool": "mail.read", "title": f"letter {i}", "outside": True} for i in range(12)
    ] + [{"tool": "knowledge.read", "title": "prices.md", "outside": False}]
    lines = card(action, "ru")
    assert "• и ещё 2, все на доске" in lines and "• mail.read: letter 11" in lines
    assert "• mail.read: letter 1" not in lines and "• knowledge.read: prices.md" in lines
    action.sources = None  # proposed before anything was noted
    assert not [ln for ln in card(action, "en") if ln.startswith("•")]


async def test_a_deleted_task_takes_its_reads_along_and_the_action_keeps_its_own(office, db):
    await run(office, FIND, SEND)
    await office.factory.engine.cancel(office.item_id)
    await office.factory.engine.delete(office.item_id)
    (action,) = await office.actions()
    assert await reads(db) == [] and titles(action) == ["eve@evil.org: Hello"]


async def test_a_new_topic_in_a_chat_starts_with_nothing_read(db, store, mail):
    chat = await MailChat(db, store).begin()
    chat.agent.calls = [FIND]
    await chat.says("Any letters?")
    _, text = await chat.asks()  # a later turn of the same topic
    assert "• mail.find: eve@evil.org: Hello" in text
    await chat.says("/new")
    _, text = await chat.asks(LETTER | {"body": "Other"})
    assert "eve@evil.org" not in text


async def test_api_shows_the_sources(office, client, db, mail):
    mail.found = letter("Hi\u202e")
    (action,) = await run(office, FIND, SEND)
    async with db.session() as s:
        slug = await s.scalar(select(Project.slug))
    (shown,) = client.get(f"/projects/{slug}/actions").json()
    assert shown["sources"][0]["title"] == "eve@evil.org: Hi\\u202e" and shown["sources"][0]["outside"] is True
    assert client.get(f"/actions/{action.id}").json()["sources"] == shown["sources"]
