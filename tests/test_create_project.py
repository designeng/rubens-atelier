"""Creating a project checks that the server's token can use the repository."""

import httpx
import pytest

from app.config import settings
from app.github import GitHub


def answers(monkeypatch, code: int, *, owner: bool = True, headers: dict | None = None):
    async def get_repo(self, repo):
        request = httpx.Request("GET", f"https://api.github.test/repos/{repo}")
        response = httpx.Response(code, request=request, headers=headers)
        response.raise_for_status()
        return {}

    async def owner_exists(self, name):
        return owner

    monkeypatch.setattr(GitHub, "get_repo", get_repo)
    monkeypatch.setattr(GitHub, "owner_exists", owner_exists)


def create(client):
    return client.post("/projects", json={"slug": "app", "repo": "acme/app"})


def test_a_repository_the_token_sees_is_accepted_without_a_warning(client, monkeypatch):
    answers(monkeypatch, 200)
    r = create(client)
    assert r.status_code == 201
    assert r.json()["warning"] is None


@pytest.mark.parametrize(
    ("code", "owner", "why"),
    [
        (404, False, "Wrong name"),
        (404, True, "has no access"),
        (401, True, "refuses the server's token"),
        (403, True, "access to acme/app"),
    ],
)
def test_a_repository_the_token_cannot_use_is_refused(client, monkeypatch, code, owner, why):
    answers(monkeypatch, code, owner=owner)
    r = create(client)
    assert r.status_code == 422
    assert why in r.json()["detail"]
    assert client.get("/projects").json() == []


@pytest.mark.parametrize(("code", "headers"), [(502, None), (403, {"x-ratelimit-remaining": "0"})])
def test_github_in_trouble_warns_and_does_not_block(client, monkeypatch, code, headers):
    answers(monkeypatch, code, headers=headers)
    r = create(client)
    assert r.status_code == 201
    assert "wasn't checked" in r.json()["warning"]


def test_github_unreachable_warns(client):
    r = create(client)  # the suite's GitHub address answers nothing
    assert r.status_code == 201
    assert "didn't answer" in r.json()["warning"]


def test_without_a_token_warns(client, monkeypatch):
    monkeypatch.setattr(settings, "github_token", "")
    r = create(client)
    assert r.status_code == 201
    assert "no GitHub token" in r.json()["warning"]
