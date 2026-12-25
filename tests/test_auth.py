from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import auth
from app.config import Settings, settings

ORIGIN = {"Origin": "https://factory.example"}


@pytest.fixture
def login_on(client, monkeypatch):
    client.base_url = "https://factory.example"  # the cookies are Secure
    for name, value in [
        ("github_client_id", "Iv1.abc"),
        ("github_client_secret", "shh"),
        ("github_allowed_users", ["Octocat"]),
        ("public_url", "https://factory.example"),
        ("api_token", "s3cret"),
    ]:
        monkeypatch.setattr(settings, name, value)


def _github(monkeypatch, login="octocat"):
    async def user(code):
        assert code == "the-code"
        return login

    monkeypatch.setattr(auth, "github_user", user)


def _sign_in(client):
    r = client.get("/auth/github", follow_redirects=False)
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    return client.get(f"/auth/github/callback?code=the-code&state={state}", follow_redirects=False)


def test_sign_in_and_out(client, login_on, monkeypatch):
    _github(monkeypatch)
    assert client.get("/projects").status_code == 401  # even from this machine
    r = _sign_in(client)
    assert r.headers["location"] == "https://factory.example/board"
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith(auth.SESSION_COOKIE))
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" in cookie
    assert client.get("/auth/me").json()["user"] == "octocat"
    assert client.get("/projects").status_code == 200

    assert client.post("/auth/logout").status_code == 403
    session = client.cookies[auth.SESSION_COOKIE]
    assert client.post("/auth/logout", headers=ORIGIN).status_code == 204
    client.cookies.set(auth.SESSION_COOKIE, session)  # a copy of the cookie is worth nothing now
    assert client.get("/projects").status_code == 401


def test_changes_need_our_origin(client, login_on, monkeypatch):
    _github(monkeypatch)
    _sign_in(client)
    body = {"slug": "shop"}
    assert client.post("/projects", json=body).status_code == 403
    assert client.post("/projects", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/projects", json=body, headers=ORIGIN).status_code == 201


def test_history_names_who_did_it(client, login_on, monkeypatch):
    _github(monkeypatch)
    _sign_in(client)
    client.post("/projects", json={"slug": "shop", "repo": "acme/shop"}, headers=ORIGIN)
    r = client.post("/projects/shop/items", json={"title": "t", "start": True}, headers=ORIGIN)
    history = client.get(f"/items/{r.json()['id']}").json()["events"]
    assert history[0]["actor"] == "github:octocat"


def test_removed_login_loses_access(client, login_on, monkeypatch):
    _github(monkeypatch)
    _sign_in(client)
    monkeypatch.setattr(settings, "github_allowed_users", ["someone-else"])
    assert client.get("/projects").status_code == 401
    assert _sign_in(client).headers["location"].endswith("/board?login_error=denied")


def test_callback_needs_the_state_of_this_browser(client, login_on, monkeypatch):
    _github(monkeypatch)
    r = client.get("/auth/github/callback?code=the-code&state=forged", follow_redirects=False)
    assert r.headers["location"].endswith("/board?login_error=failed")
    assert client.get("/projects").status_code == 401


def test_token_still_works_and_login_is_off_by_default(client, login_on, monkeypatch):
    assert client.get("/projects", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    monkeypatch.setattr(settings, "github_client_id", "")
    assert client.get("/auth/github").status_code == 404
    assert client.get("/auth/me").json() == {"login_url": None, "user": None}


async def test_github_user(login_on):
    def handle(request):
        if request.url.path == "/login/oauth/access_token":
            good = b"code=good" in request.content
            return httpx.Response(200, json={"access_token": "t"} if good else {"error": "bad_verification_code"})
        assert request.headers["authorization"] == "Bearer t"
        return httpx.Response(200, json={"login": "octocat"})

    transport = httpx.MockTransport(handle)
    assert await auth.github_user("good", transport=transport) == "octocat"
    with pytest.raises(ValueError, match="bad_verification_code"):
        await auth.github_user("bad", transport=transport)


def test_login_needs_a_secret_and_a_list():
    with pytest.raises(ValueError, match="ALLOWED_USERS"):
        Settings(github_client_id="x", github_client_secret="y", _env_file=None)


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://factory.example", "factory.example"])
def test_login_needs_https(url):
    with pytest.raises(ValueError, match="only over HTTPS"):
        Settings(
            github_client_id="x", github_client_secret="y", github_allowed_users=["a"], public_url=url, _env_file=None
        )
