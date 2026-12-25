"""An answer `merged` is checked with GitHub."""

import httpx
import pytest
from sqlalchemy import update

from app.api import app
from app.db import WorkItem
from app.github import GitHub


@pytest.fixture
def at_the_merge_gate(client, db):
    client.post("/projects", json={"slug": "app", "repo": "acme/app"})
    item = client.post("/projects/app/items", json={"title": "Now", "start": True}).json()
    for verdict in ("ready", "done", "done", "approved", "done", "passed", "manual"):
        version = client.get(f"/items/{item['id']}").json()["version"]
        client.portal.call(app.state.engine.advance, item["id"], version, verdict)

    async def open_pr(url="https://github.com/acme/app/pull/7"):
        async with db.session() as s:
            await s.execute(update(WorkItem).where(WorkItem.id == item["id"]).values(pr_url=url))
            await s.commit()

    client.portal.call(open_pr)
    detail = client.get(f"/items/{item['id']}").json()
    return item["id"], detail["open_request"]["id"], open_pr


def _github(monkeypatch, answer):
    async def get_pr(self, repo, number):
        assert (repo, number) == ("acme/app", 7)
        if isinstance(answer, Exception):
            raise answer
        return {"number": number} | answer

    monkeypatch.setattr("app.config.settings.github_token", "t")
    monkeypatch.setattr(GitHub, "get_pr", get_pr)


@pytest.mark.parametrize(
    "answer, code, says",
    [
        ({"state": "open", "merged": False}, 409, "isn't merged yet"),
        ({"state": "closed", "merged": False}, 409, "closed without merging"),
        (httpx.ConnectError("down"), 502, "try again"),
    ],
)
def test_merged_is_refused_until_github_agrees(client, at_the_merge_gate, monkeypatch, answer, code, says):
    item_id, request_id, _ = at_the_merge_gate
    _github(monkeypatch, answer)
    r = client.post(f"/requests/{request_id}/answer", json={"option": "merged"})
    assert r.status_code == code and says in r.json()["detail"]
    assert client.get(f"/items/{item_id}").json()["state"] == "awaiting_merge"


def test_merged_is_taken_once_github_agrees(client, at_the_merge_gate, monkeypatch):
    item_id, request_id, _ = at_the_merge_gate
    _github(monkeypatch, {"state": "closed", "merged_at": "2026-01-01T00:00:00Z"})
    assert client.post(f"/requests/{request_id}/answer", json={"option": "merged"}).json() == {"advanced": True}
    assert client.get(f"/items/{item_id}").json()["state"] == "reflect"


def test_without_a_pull_request_or_a_token_nothing_counts_as_merged(client, at_the_merge_gate, monkeypatch):
    _, request_id, open_pr = at_the_merge_gate
    monkeypatch.setattr("app.config.settings.github_token", "")
    r = client.post(f"/requests/{request_id}/answer", json={"option": "merged"})
    assert r.status_code == 409 and "HARNESS_GITHUB_TOKEN" in r.json()["detail"]
    client.portal.call(open_pr, None)
    r = client.post(f"/requests/{request_id}/answer", json={"option": "merged"})
    assert r.status_code == 409 and "no pull request" in r.json()["detail"]


def test_the_other_answers_ask_github_nothing(client, at_the_merge_gate, monkeypatch):
    item_id, request_id, _ = at_the_merge_gate
    _github(monkeypatch, AssertionError("asked"))
    assert client.post(f"/requests/{request_id}/answer", json={"option": "abandon"}).status_code == 200
    assert client.get(f"/items/{item_id}").json()["state"] == "cancelled"
