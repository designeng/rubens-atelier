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
from app.connectors.mail import Mail, MailSettings, _parse, _utf7
from app.db import Employee, EmployeeAction, utcnow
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


# Settings


def test_the_password_stays_out_of_errors_and_agents(mail):
    assert mail.secret_env == ("HARNESS_MAIL_PASSWORD",)
    with pytest.raises(ValidationError) as e:
        MailSettings(address="nonsense", password="s3cret", _env_file=None)
    assert "s3cret" not in str(e.value) and "project" in str(e.value)


def test_folder_names_are_spelled_as_imap_does():
    assert _utf7("INBOX") == "INBOX" and _utf7("A&B") == "A&-B"
    assert _utf7("Отправленные") == "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"
