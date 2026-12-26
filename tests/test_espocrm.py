"""The EspoCRM connector, against a stand-in for its API that answers as version 10 does."""

import json
import re

import httpx
import pytest
from pydantic import ValidationError

from app.connectors import Effect, Scope, ToolError
from app.connectors.espocrm import EspoCrm, EspoSettings

OFFICE = Scope("office", "anna", "a1")
DEAL = {"id": "d1", "name": "Acme: подписка", "stage": "Proposal", "amount": 1200, "amountCurrency": "USD",
        "closeDate": "2027-01-31", "accountName": "Acme GmbH", "versionNumber": 1}
CHANGE = {"id": "d1", "name": DEAL["name"], "version": 1, "stage": "Negotiation"}
NOTE = {"type": "deal", "id": "d1", "name": DEAL["name"], "text": "Bob called back"}


class Crm:
    def __init__(self):
        self.deal, self.notes, self.requests = dict(DEAL), [], []
        self.write_fails: Exception | httpx.Response | None = None
        self.happens_anyway = False
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v1/")
        if self.down:
            raise httpx.ConnectError("no route")
        if request.headers["x-api-key"] != "k":
            return httpx.Response(401)
        if request.method == "GET":
            if path == "Opportunity":
                hit = request.url.params.get("textFilter", "") in self.deal["name"]
                return httpx.Response(200, json={"total": 30 if hit else 0, "list": [self.deal] if hit else []})
            if path == "Opportunity/d1/stream":
                return httpx.Response(200, json={"list": self.notes})
            return httpx.Response(200, json=self.deal) if path == "Opportunity/d1" else httpx.Response(404)
        if self.write_fails is None or self.happens_anyway:
            body = json.loads(request.content)
            if request.method == "POST":
                record = {"id": "n1", "post": body["post"], "createdAt": "2026-12-24", "createdByName": "anna"}
                self.notes.append(record)
            elif int(request.headers["x-version-number"]) != self.deal["versionNumber"]:
                return httpx.Response(409, headers={"X-Status-Reason": "modified"})
            else:
                self.deal |= body | {"versionNumber": self.deal["versionNumber"] + 1}
                record = self.deal
        if isinstance(self.write_fails, Exception):
            raise self.write_fails
        return self.write_fails or httpx.Response(200, json=record)

    def writes(self):
        return [r for r in self.requests if r.method != "GET"]


@pytest.fixture
def crm():
    return Crm()


@pytest.fixture
def espo(crm):
    config = EspoSettings(url="http://crm.test/", api_key="k", project="office", _env_file=None)
    return EspoCrm(config, httpx.MockTransport(crm))


async def test_finds_and_reads_records(espo, crm):
    found = await espo.search(OFFICE, {"type": "deal", "query": "Acme"})
    assert found.startswith("d1 | Acme: подписка | Proposal | 1200 | USD") and "[29 more left out]" in found
    assert await espo.search(OFFICE, {"type": "deal", "query": "Nobody"}) == "Nothing found."
    crm.notes = [{"post": "Call\nlater", "createdAt": "2026-12-24", "createdByName": "Bob"}]
    text = await espo.read(OFFICE, {"type": "deal", "id": "d1"})
    assert "version: 1" in text and "closeDate: 2027-01-31" in text and "Call\nlater" in text


async def test_another_project_gets_nothing(espo, crm):
    for tool in espo.tools:
        with pytest.raises(ToolError, match="no CRM"):
            await (tool.check or tool.run)(Scope("other", "eve"), CHANGE | NOTE | {"query": ""})
    assert crm.requests == []


async def test_an_id_cannot_lead_elsewhere(espo, crm):
    for bad in ("../User/1", "d1/stream", "d1?x=1", ""):
        with pytest.raises(ToolError, match="no record"):
            await espo.read(OFFICE, {"type": "deal", "id": bad})
    assert crm.requests == []


@pytest.mark.parametrize(
    "wrong, why",
    [
        ({"name": "Other deal"}, "is called 'Acme"),
        ({"stage": None}, "nothing to change"),
        ({"close_date": "soon"}, "must look like"),
        ({"version": 0}, "has changed"),
        ({"id": "d2"}, "no such record"),
    ],
)
async def test_a_change_that_cannot_work_is_not_proposed(espo, crm, wrong, why):
    with pytest.raises(ToolError, match=re.escape(why)):
        await espo.check_update(OFFICE, CHANGE | wrong)
    assert crm.writes() == []


async def test_changes_only_what_was_approved(espo, crm):
    await espo.check_update(OFFICE, CHANGE)
    done = await espo.update_deal(OFFICE, CHANGE | {"amount": 0})
    assert done == Effect("changed: stage = Negotiation, amount = 0", ref="Opportunity/d1", version="2")
    (write,) = crm.writes()
    assert json.loads(write.content) == {"stage": "Negotiation", "amount": 0}
    # The deal has moved on: the approval was for what the person saw.
    with pytest.raises(ToolError, match="has changed"):
        await espo.update_deal(OFFICE, CHANGE)


async def test_adds_a_note_with_a_reference_to_the_action(espo, crm):
    await espo.check_note(OFFICE, NOTE)
    assert await espo.verify_note(OFFICE, NOTE) is None
    assert (await espo.add_note(OFFICE, NOTE)).ref == "Note/n1"
    assert crm.notes[0]["post"] == "Bob called back\n\n[action a1]"
    assert await espo.verify_note(OFFICE, NOTE) == Effect("the note is in the CRM", ref="Note/n1")
    assert await espo.verify_note(Scope("office", "anna", "a2"), NOTE) is None
    with pytest.raises(ToolError, match="empty"):
        await espo.check_note(OFFICE, NOTE | {"text": " "})


async def test_a_refusal_is_certain(espo, crm):
    crm.write_fails = httpx.Response(400, headers={"X-Status-Reason": "field: stage, type: valid"})
    with pytest.raises(ToolError, match="field: stage"):
        await espo.update_deal(OFFICE, CHANGE)
    crm.down = True
    with pytest.raises(ToolError, match="nothing was changed"):
        await espo.update_deal(OFFICE, CHANGE)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.Response(502)])
async def test_a_broken_answer_leaves_the_outcome_open_until_it_is_looked_up(espo, crm, failure):
    crm.write_fails = failure
    with pytest.raises(httpx.HTTPError):  # not a ToolError: it may have happened
        await espo.update_deal(OFFICE, CHANGE)
    assert await espo.verify_update(OFFICE, CHANGE) is None
    crm.happens_anyway = True
    with pytest.raises(httpx.HTTPError):
        await espo.update_deal(OFFICE, CHANGE)
    found = await espo.verify_update(OFFICE, CHANGE)
    # A colleague may have made the same change, so it proves less than the CRM's own answer.
    assert (found.ref, found.version, found.exact) == ("Opportunity/d1", "2", False)


async def test_an_odd_answer_does_not_make_a_change_uncertain(espo, crm):
    crm.write_fails = httpx.Response(200, text="<html>")
    done = await espo.update_deal(OFFICE, CHANGE)
    assert (done.ref, done.version) == ("Opportunity/d1", "")


async def test_a_wrong_key_is_for_a_person_to_fix(crm):
    config = EspoSettings(url="http://crm.test", api_key="wrong", project="office", _env_file=None)
    with pytest.raises(ToolError, match="refused the API key"):
        await EspoCrm(config, httpx.MockTransport(crm)).search(OFFICE, {"type": "deal", "query": ""})


def test_incomplete_settings_stop_the_services():
    with pytest.raises(ValidationError):
        EspoSettings(url="http://crm.test", project="office", _env_file=None)


async def test_a_record_is_its_companys(espo):
    (source,) = (await espo.read(OFFICE, {"type": "deal", "id": "d1"})).sources
    assert (source.title, source.ref, source.outside) == ("deal: Acme: подписка", "Opportunity/d1", True)
    (source,) = (await espo.search(OFFICE, {"type": "deal", "query": "Acme"})).sources
    assert source.title == "search, deal: Acme"
    assert (await espo.search(OFFICE, {"type": "deal", "query": "Nobody"})).sources == ()
