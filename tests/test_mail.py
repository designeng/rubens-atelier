"""The mail connector, against stand-ins for imaplib's and smtplib's connections."""

import asyncio
import imaplib
import smtplib
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import update

from app import approvals, toolbox
from app.connectors import Effect, Scope, ToolError
from app.connectors.mail import Mail, MailRules, MailSettings, _parse, _utf7
from app.db import Employee, EmployeeAction, WorkItem, utcnow
from app.models import ActionOrigin
from tests.test_approvals import MailChat, Office, age, receipts, status

OFFICE = Scope("office", "anna")
LETTER = b"""From: Bob <bob@example.com>\r
To: team@example.org\r
Subject: =?utf-8?b?0KbQtdC90LA=?=\r
Date: Thu, 24 Dec 2026 10:00:00 +0000\r
Message-ID: <q1@example.com>\r
References: <q0@example.com>\r
Content-Type: text/plain; charset=utf-8\r
\r
How much is Basic?\r
"""
REPLY = {"id": "7-1", "to": "bob@example.com", "subject": "Re: Цена", "body": "10 euros.\n\nAnna"}


class Server:
    """A mailbox. Conversations with it go through `imap` and `smtp`, made as the libraries' classes are."""

    def __init__(self):
        self.letters: dict[int, bytes] = {1: LETTER}
        self.flags: dict[int, set[str]] = {}
        self.sent: list = []
        self.searches: list[tuple] = []
        self.selected: list[tuple[str, bool]] = []
        self.password = "abcdefgh"
        self.breaks: Exception | None = None  # what handing a letter over ends with
        self.accepted_anyway = False
        self.smtp_down = False

    def imap(self, host, port, ssl_context, timeout):
        assert ssl_context.check_hostname
        return Imap(self)

    def smtp(self, host, port, local_hostname, context, timeout):
        assert context.check_hostname and local_hostname == "localhost"
        if self.smtp_down:
            raise ConnectionRefusedError
        return Smtp(self)


class Imap:
    capabilities = ("IMAP4REV1", "X-GM-EXT-1")
    literal = None

    def __init__(self, server):
        self.server = server

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def login(self, user, password):
        if password != self.server.password:
            raise imaplib.IMAP4.error("bad credentials")

    def select(self, folder, readonly):
        self.folder, self.readonly = folder, readonly
        self.server.selected.append((folder, readonly))
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"7"]

    def list(self):
        return "OK", [rb'(\HasNoChildren) "/" "INBOX"', rb'(\HasNoChildren \Sent) "/" "[Gmail]/&BB4-"']

    def uid(self, command, *args):
        s = self.server
        if command == "SEARCH":
            s.searches.append((*args, self.literal))
            if "Message-ID" in args:
                assert self.folder == '"[Gmail]/&BB4-"'
                hit = any(f'"{m["Message-ID"]}"' == args[-1] for m in s.sent)
                return "OK", [b"1" if hit else b""]
            if args[0] == "UID":  # "n:*" always includes the last letter, as real servers do
                first = int(args[1].partition(":")[0])
                last = max(s.letters, default=0)
                return "OK", [" ".join(str(u) for u in s.letters if u >= first or u == last).encode()]
            uids = [u for u in s.letters if "UNANSWERED" not in args or r"\Answered" not in s.flags.get(u, ())]
            return "OK", [" ".join(map(str, uids)).encode()]
        if command == "FETCH":
            assert "BODY.PEEK" in args[1] and self.readonly  # reading must not mark letters as read
            rows = []
            for uid in map(int, args[0].split(",")):
                if uid in s.letters:
                    raw = s.letters[uid]
                    if "HEADER" in args[1]:
                        raw = raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
                    flags = " ".join(s.flags.get(uid, ())).encode()
                    rows += [(b"1 (UID %d BODY[] {%d}" % (uid, len(raw)), raw), b" FLAGS (%s))" % flags]
            return "OK", rows or [None]
        assert command == "STORE" and not self.readonly
        s.flags.setdefault(int(args[0]), set()).add(args[2].strip("()"))
        return "OK", [None]


class Smtp:
    def __init__(self, server):
        self.server = server

    def login(self, user, password):
        if password != self.server.password:
            raise smtplib.SMTPAuthenticationError(535, b"no")

    def send_message(self, letter):
        if self.server.breaks is None or self.server.accepted_anyway:
            self.server.sent.append(_parse(letter.as_bytes()))
        if self.server.breaks:
            raise self.server.breaks

    def close(self):
        pass


@pytest.fixture
def server(monkeypatch):
    s = Server()
    monkeypatch.setattr("app.connectors.mail.imaplib.IMAP4_SSL", s.imap)
    monkeypatch.setattr("app.connectors.mail.smtplib.SMTP_SSL", s.smtp)
    return s


@pytest.fixture
def mail(server, monkeypatch):
    config = MailSettings(
        address="team@example.org", password="abcd efgh", project="office", sender_name="Команда", _env_file=None
    )
    plugin = Mail(config)
    monkeypatch.setattr(toolbox, "plugins", {"mail": plugin})
    return plugin


# Reading


async def test_search_lists_letters_and_never_reads_the_query_as_a_command(mail, server):
    server.letters[2] = LETTER.replace(b"bob@", b"eve@")
    server.flags[1] = {r"\Answered"}
    found = await mail.search(OFFICE, {"query": 'цена" DELETED\r\nx'})
    first, second = found.splitlines()
    assert first.startswith("7-2 | ") and "eve@example.com" in first and "Цена" in first
    assert second.endswith("[answered]") and not first.endswith("[answered]")
    assert server.searches[0] == ("CHARSET", "UTF-8", "X-GM-RAW", 'цена" DELETED\r\nx'.encode())
    assert "7-1" not in await mail.search(OFFICE, {"query": "", "unanswered": True})
    assert all(readonly for _, readonly in server.selected)
    server.letters.clear()
    assert await mail.search(OFFICE, {"query": ""}) == "Nothing found."


async def test_read_shows_the_text_and_where_a_reply_would_go(mail, server):
    text = await mail.read(OFFICE, {"id": "7-1"})
    assert "Subject: Цена" in text and "Reply goes to: bob@example.com" in text and "How much is Basic?" in text
    assert await mail.read(OFFICE, {"id": "7-1", "offset": 14}) != text

    server.letters[2] = (
        b'From: Bob <bob@example.com>\r\nReply-To: sales@example.com\r\nContent-Type: multipart/mixed; boundary="b"\r\n'
        b"\r\n--b\r\nContent-Type: text/html; charset=nonsense\r\n\r\n<style>p{}</style><p>Hello<br>there</p>\r\n"
        b"--b\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=offer.pdf\r\n\r\nx\r\n--b--"
    )
    text = await mail.read(OFFICE, {"id": "7-2"})
    assert "Reply goes to: sales@example.com" in text and "offer.pdf" in text
    assert text.endswith("Hello\nthere") and "p{}" not in text


@pytest.mark.parametrize("ref", ["7-9", "8-1", "1", "7-1:*", ""])
async def test_only_letters_of_the_mailbox_can_be_read(mail, ref):
    with pytest.raises(ToolError, match="no letter"):
        await mail.read(OFFICE, {"id": ref})


async def test_another_project_has_no_access(mail, server):
    other = Scope("other", "anna")
    for tool in mail.tools:
        with pytest.raises(ToolError, match="no mailbox"):
            await tool.run(other, {"query": "", **REPLY})
    with pytest.raises(ToolError, match="no mailbox"):
        await mail.check_reply(other, REPLY)
    assert server.selected == [] and server.sent == []


async def test_a_refused_login_is_explained_without_the_password(mail, server):
    server.password = "changed"
    with pytest.raises(ToolError, match="refused the login") as e:
        await mail.search(OFFICE, {"query": ""})
    assert "abcd" not in str(e.value)


# Answering


async def test_a_reply_goes_to_the_sender_and_into_the_thread(mail, server):
    done = await mail.reply(Scope("office", "anna", "a1"), REPLY)
    assert done == Effect("sent to bob@example.com", ref="<action-a1@example.org>")
    (sent,) = server.sent
    assert (sent["To"], sent["Subject"], sent["From"]) == ("bob@example.com", "Re: Цена", "Команда <team@example.org>")
    assert (sent["In-Reply-To"], sent["References"]) == ("<q1@example.com>", "<q0@example.com> <q1@example.com>")
    assert sent["Message-ID"] == "<action-a1@example.org>"
    assert sent.get_content().replace("\r\n", "\n") == REPLY["body"] + "\n"
    assert server.flags[1] == {r"\Answered"}


@pytest.mark.parametrize(
    "change, why",
    [
        ({"to": "eve@example.com"}, "goes to bob@example.com"),
        ({"to": "bob@example.com, eve@example.com"}, "goes to bob@example.com"),
        ({"subject": "Hi\r\nBcc: eve@example.com"}, "single line"),
        ({"body": " "}, "empty"),
        ({"body": "\ud800"}, "no letter can be made"),
        ({"id": "7-5"}, "no letter"),
    ],
)
async def test_a_reply_that_is_wrong_is_never_proposed_nor_sent(db, store, mail, server, change, why):
    office = await Office(db, store).open({"mail.reply": "approve"})
    office.agent.calls = [("mail.reply", REPLY | change)]
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    assert why in office.agent.replies[0] and await office.actions() == []
    with pytest.raises(ToolError, match=why):
        await mail.reply(OFFICE, REPLY | change)
    assert server.sent == []


async def test_the_mailbox_does_not_answer_itself(mail, server):
    server.letters[1] = LETTER.replace(b"bob@example.com", b"Team@example.org")
    with pytest.raises(ToolError, match="can't be answered"):
        await mail.check_reply(OFFICE, REPLY | {"to": "team@example.org"})


@pytest.mark.parametrize(
    "trouble",
    [
        {"smtp_down": True},
        {"breaks": smtplib.SMTPDataError(550, b"spam")},
        {"breaks": smtplib.SMTPRecipientsRefused({})},
    ],
)
async def test_certain_refusals_say_that_nothing_was_sent(mail, server, trouble):
    for field, value in trouble.items():
        setattr(server, field, value)
    with pytest.raises(ToolError, match="nothing was sent"):
        await mail.reply(OFFICE, REPLY)


async def _approved(db, store) -> tuple[Office, EmployeeAction]:
    office = await Office(db, store).open({"mail.reply": "approve"})
    office.agent.calls = [("mail.reply", REPLY)]
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    (action,) = await office.actions()
    await approvals.approve(db, action.id, action.digest, "Ann")
    return office, action


@pytest.mark.parametrize("accepted, expected", [(True, "done"), (False, "unknown")])
async def test_a_broken_connection_is_cleared_up_by_the_sent_letters(db, store, mail, server, accepted, expected):
    office, action = await _approved(db, store)
    server.breaks, server.accepted_anyway = smtplib.SMTPServerDisconnected("gone"), accepted
    await toolbox.execute(db, action.id)
    assert await status(db, action.id) == expected
    assert len(server.sent) == accepted
    if accepted:
        assert "found among the sent letters" in await office.news()
        (receipt,) = await receipts(db, action.id)
        assert (receipt.source, receipt.exact, receipt.ref) == ("lookup", True, f"<action-{action.id}@example.org>")


async def test_a_letter_sent_by_a_process_that_died_is_found(db, store, mail, server, monkeypatch):
    _, action = await _approved(db, store)

    sending = mail._send

    def dies(draft):
        sending(draft)
        raise asyncio.CancelledError

    monkeypatch.setattr(mail, "_send", dies)
    with pytest.raises(asyncio.CancelledError):
        await toolbox.execute(db, action.id)
    await age(db, action.id, started_at=utcnow() - approvals.STALE - timedelta(seconds=1))
    await approvals.sweep(db)
    assert await status(db, action.id) == "unknown"
    assert await toolbox.recheck(db) == [action.id] and await status(db, action.id) == "done"
    assert await toolbox.recheck(db) == [] and len(server.sent) == 1


async def test_an_outcome_nothing_proves_is_looked_up_only_for_a_while(db, store, mail, server):
    _, action = await _approved(db, store)
    server.breaks = TimeoutError()
    await toolbox.execute(db, action.id)
    assert await toolbox.recheck(db) == [] and await status(db, action.id) == "unknown"
    await age(db, action.id, finished_at=utcnow() - approvals.RECHECK)
    assert await approvals.uncertain(db) == []


async def test_chat_shows_whom_the_letter_goes_to(db, store, mail, server):
    chat = await MailChat(db, store).begin()
    async with db.session() as s:
        await s.execute(update(Employee).values(permissions={"mail.reply": "approve"}))
        await s.commit()
    chat.agent.calls = [("mail.reply", REPLY)]
    _, card = await chat.says("Answer Bob")
    assert "to: bob@example.com" in card and "subject: Re: Цена" in card and "│ 10 euros." in card
    _, texts = await chat.press("Do it")
    assert "sent to bob@example.com" in texts[0] and len(server.sent) == 1


# New letters

NEW = {"to": "carol@example.net", "subject": "Прогноз", "body": "Sunny."}


async def test_a_new_letter_is_sent_once_approved_and_found_if_the_connection_breaks(db, store, mail, server):
    office = await Office(db, store).open({"mail.send": "approve"})
    office.agent.calls = [("mail.send", NEW)]
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    (action,) = await office.actions()
    assert server.sent == [] and action.args == NEW
    await approvals.approve(db, action.id, action.digest, "Ann")
    server.breaks, server.accepted_anyway = smtplib.SMTPServerDisconnected("gone"), True
    await toolbox.execute(db, action.id)
    assert await status(db, action.id) == "done"
    (sent,) = server.sent
    assert (sent["To"], sent["Subject"], sent["In-Reply-To"]) == ("carol@example.net", "Прогноз", None)
    assert sent["Message-ID"] == f"<action-{action.id}@example.org>"


@pytest.mark.parametrize(
    "change, why",
    [
        ({"to": "carol@example.net, eve@example.com"}, "one e-mail address"),
        ({"to": "Carol <carol@example.net>"}, "one e-mail address"),
        ({"to": "carol@example.net\r\nBcc: eve@example.com"}, "one e-mail address"),
        ({"to": "Team@example.org"}, "own address"),
        ({"subject": "Hi\r\nBcc: eve@example.com"}, "single line"),
        ({"body": " "}, "empty"),
    ],
)
async def test_a_new_letter_that_is_wrong_is_never_proposed_nor_sent(mail, server, change, why):
    for attempt in (mail.check_send, mail.send):
        with pytest.raises(ToolError, match=why):
            await attempt(OFFICE, NEW | change)
    assert server.sent == []


async def test_the_rules_say_whom_a_new_letter_may_go_to_and_sign_it(mail, server):
    for rules in ({"allowed": ["example.com"]}, {"blocked": ["carol@example.net"]}):
        with pytest.raises(ToolError, match="may write to"):
            await mail.send(ruled(**rules), NEW)
    assert server.sent == []
    assert mail.sign(ruled(signature="Team"), NEW)["body"] == "Sunny.\n\nTeam"
    await mail.send(ruled(allowed=["example.net"]), NEW)
    assert len(server.sent) == 1


async def test_replies_and_new_letters_share_the_daily_limit(db, store, mail, server):
    office = await Office(db, store).open({"mail.reply": "approve", "mail.send": "approve"})
    async with db.session() as s:
        await s.execute(update(Employee).values(settings={"mail": {"daily_limit": 1}}))
        await s.commit()
    office.agent.calls = [("mail.reply", REPLY), ("mail.send", NEW)]
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    first, second = await office.actions()
    for action in (first, second):
        await approvals.approve(db, action.id, action.digest, "Ann")
        await toolbox.execute(db, action.id)
    assert await status(db, first.id) == "done" and await status(db, second.id) == "failed"
    assert len(server.sent) == 1


# What one employee may do with the mailbox


def ruled(**rules) -> Scope:
    return Scope("office", "anna", settings=MailRules(**rules).model_dump())


def from_(sender: str, headers: str = "") -> bytes:
    letter = LETTER.replace(b"Bob <bob@example.com>", sender.encode())
    return letter.replace(b"Subject:", headers.encode() + b"Subject:")



@pytest.mark.parametrize(
    "rules, seen",
    [
        ({}, {1, 2, 3, 4}),
        ({"allowed": ["BOB@example.com"]}, {1}),
        ({"allowed": ["@example.com"]}, {1, 2}),
        ({"allowed": ["example.com"], "blocked": ["eve@example.com"]}, {1}),
        ({"blocked": ["example.com"]}, {3, 4}),
        ({"allowed": ["other.org"]}, {3}),
    ],
)
async def test_an_employee_sees_only_the_senders_its_rules_let_through(mail, server, rules, seen):
    server.letters = {
        1: LETTER,
        2: from_("eve@example.com"),
        3: from_('"bob@example.com" <mallory@other.org>'),  # the name is not the address
        4: from_("bob@mail.example.com"),  # a subdomain is another domain
    }
    found = await mail.search(ruled(**rules), {"query": ""})
    assert {int(line.split(" ")[0].partition("-")[2]) for line in found.splitlines()} == seen
    for uid in server.letters:
        if uid in seen:
            await mail.read(ruled(**rules), {"id": f"7-{uid}"})
        else:
            with pytest.raises(ToolError, match="no letter"):
                await mail.read(ruled(**rules), {"id": f"7-{uid}"})
            with pytest.raises(ToolError, match="no letter"):
                await mail.check_reply(ruled(**rules), REPLY | {"id": f"7-{uid}"})


async def test_letters_hidden_by_the_rules_dont_crowd_out_the_others(mail, server):
    server.letters = {1: LETTER} | {uid: from_("eve@spam.org") for uid in range(2, 130)}
    found = await mail.search(ruled(allowed=["example.com"]), {"query": ""})
    assert found.startswith("7-1 | ") and len(found.splitlines()) == 1


async def test_reply_to_cannot_lead_an_answer_outside_the_rules(mail, server):
    server.letters[1] = from_("bob@example.com", "Reply-To: eve@evil.org\r\n")
    scope = ruled(allowed=["example.com"])
    assert "cannot be answered: eve@evil.org" in await mail.read(scope, {"id": "7-1"})
    with pytest.raises(ToolError, match="not an address you may answer"):
        await mail.reply(scope, REPLY | {"to": "eve@evil.org"})
    assert server.sent == []


@pytest.mark.parametrize(
    "sender, header",
    [
        ("bob@example.com", "Auto-Submitted: auto-replied\r\n"),
        ("bob@example.com", "Precedence: bulk\r\n"),
        ("bob@example.com", "List-Id: <news.example.com>\r\n"),
        ("bob@example.com", "Return-Path: <>\r\n"),
        ("no-reply@example.com", ""),
        ("MAILER-DAEMON@example.com", ""),
    ],
)
async def test_programs_are_not_answered_unless_the_rules_say_so(mail, server, sender, header):
    server.letters[1] = from_(sender, header)
    args = REPLY | {"to": sender}
    with pytest.raises(ToolError, match="a program sent it"):
        await mail.check_reply(ruled(), args)
    await mail.check_reply(ruled(skip_automated=False), args)


@pytest.mark.parametrize("entry", ["bob", "a@b@c.com", "*.example.com", "a@x.com, b@x.com"])
def test_rules_refuse_what_is_neither_an_address_nor_a_domain(entry):
    with pytest.raises(ValidationError, match="neither an address nor a domain"):
        MailRules(allowed=[entry])


async def _ruled_office(db, store, *letters: str, **rules) -> Office:
    office = await Office(db, store).open({"mail.reply": "approve"})
    async with db.session() as s:
        await s.execute(update(Employee).values(settings={"mail": MailRules(**rules).model_dump()}))
        await s.commit()
    office.agent.calls = [("mail.reply", REPLY | {"body": body}) for body in letters]
    await office.factory.engine.start(office.item_id)
    await office.factory.drain()
    return office


async def test_the_signature_is_on_the_card_and_in_the_letter_once(db, store, mail, server):
    office = await _ruled_office(db, store, "10 euros.", "Yes.\n\n-- \nTeam", signature="-- \r\nTeam")
    first, second = await office.actions()
    assert first.args["body"] == "10 euros.\n\n-- \nTeam" and second.args["body"] == "Yes.\n\n-- \nTeam"
    await approvals.approve(db, first.id, first.digest, "Ann")
    await toolbox.execute(db, first.id)
    assert server.sent[0].get_content().replace("\r\n", "\n") == first.args["body"] + "\n"


async def test_the_daily_limit_and_newer_rules_hold_when_an_approved_reply_is_sent(db, store, mail, server):
    office = await _ruled_office(db, store, "One.", "Two.", "Three.", daily_limit=1)
    one, two, three = await office.actions()
    for action in (one, two, three):
        await approvals.approve(db, action.id, action.digest, "Ann")
    await toolbox.execute(db, one.id)
    await toolbox.execute(db, two.id)
    assert await status(db, one.id) == "done" and await status(db, two.id) == "failed"
    assert "limit of 1 in 24 hours" in await office.news()

    async with db.session() as s:  # the sender was blocked after the approval
        await s.execute(update(Employee).values(settings={"mail": {"blocked": ["bob@example.com"]}}))
        await s.commit()
    await toolbox.execute(db, three.id)
    assert await status(db, three.id) == "failed" and len(server.sent) == 1


def test_the_rules_are_set_and_checked_over_the_api(client, mail):
    client.post("/projects", json={"slug": "office"})
    options = client.get("/employees/options").json()
    assert options["connectors"][0]["configurable"] is True
    anna = {"slug": "anna", "name": "Anna", "role": "support", "connectors": ["mail"]}
    wrong = anna | {"settings": {"mail": {"allowed": ["bob"]}}}
    assert "neither an address" in client.post("/projects/office/employees", json=wrong).json()["detail"]
    unknown = anna | {"settings": {"crm": {}}}
    assert client.post("/projects/office/employees", json=unknown).status_code == 422
    made = client.post(
        "/projects/office/employees", json=anna | {"settings": {"mail": {"allowed": ["@Example.com "]}}}
    ).json()
    assert made["settings"]["mail"]["allowed"] == ["example.com"] and made["settings"]["mail"]["skip_automated"]
    url = f"/employees/{made['id']}"
    # A change of something else keeps the rules, and so does taking the connector away.
    assert client.patch(url, json={"connectors": []}).json()["settings"] == made["settings"]
    assert client.patch(url, json={"settings": {"mail": {}}}).json()["settings"]["mail"]["allowed"] == []
    assert client.patch(url, json={"settings": None}).status_code == 422


# The letter a reply answers, for the person who approves it


async def test_the_answered_letter_can_be_read_before_approving(client, db, mail, server):
    client.post("/projects", json={"slug": "office"})
    anna = {"slug": "anna", "name": "Anna", "role": "support", "connectors": ["mail"]}
    anna["permissions"] = {"mail.reply": "approve"}
    client.post("/projects/office/employees", json=anna)
    item = client.post("/projects/office/items", json={"title": "Reply", "employee": "anna", "start": True}).json()
    async with db.session() as s:
        version = (await s.get(WorkItem, item["id"])).version
    origin = ActionOrigin(item_id=item["id"], step=version)
    await approvals.propose(db, "office", "anna", origin, "mail", "reply", REPLY)
    (action,) = client.get("/projects/office/actions").json()
    assert action["has_original"] is True
    url = f"/actions/{action['id']}/original"
    found = client.get(url).json()
    assert ["From", "Bob <bob@example.com>"] in found["fields"] and "How much is Basic?" in found["text"]
    assert all(readonly for _, readonly in server.selected)  # reading marks nothing
    assert client.get("/actions/nope/original").status_code == 404

    server.letters[1] = LETTER.replace(b"How much", "\u202eHow much".encode())  # hidden characters are spelled out
    assert "\u202e" not in client.get(url).json()["text"]

    async with db.session() as s:  # the rules of now decide what may be read
        await s.execute(update(Employee).values(settings={"mail": {"blocked": ["bob@example.com"]}}))
        await s.commit()
    assert client.get(url).status_code == 404

    async with db.session() as s:
        await s.execute(update(Employee).values(settings={}))
        await s.commit()
    server.password = "changed"
    refused = client.get(url)
    assert refused.status_code in (404, 502) and "abcd" not in refused.text
    server.password = "abcdefgh"
    server.letters.clear()
    assert "no letter" in client.get(url).json()["detail"]


# Settings


def test_the_password_stays_out_of_errors_and_agents(mail):
    assert mail.secret_env == ("HARNESS_MAIL_PASSWORD",)
    with pytest.raises(ValidationError) as e:
        MailSettings(address="nonsense", password="s3cret", _env_file=None)
    assert "s3cret" not in str(e.value) and "project" in str(e.value)


def test_folder_names_are_spelled_as_imap_does():
    assert _utf7("INBOX") == "INBOX" and _utf7("A&B") == "A&-B"
    assert _utf7("Отправленные") == "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"


async def test_a_letter_is_an_outsiders_and_its_senders(mail, server):
    (source,) = (await mail.read(OFFICE, {"id": "7-1"})).sources
    assert (source.outside, source.ref, source.owner) == (True, "7-1", "bob@example.com")
    assert "bob@example.com" in source.title and source.title.endswith(": Цена")
    (source,) = (await mail.search(OFFICE, {"query": "цена"})).sources
    assert (source.title, source.outside, source.owner) == ("search: цена", True, "")
    server.letters.clear()
    assert (await mail.search(OFFICE, {"query": ""})).sources == ()
