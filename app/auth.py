"""Who may call the API: the holder of HARNESS_API_TOKEN, or a person signed in with GitHub.

The token is for automation (the MCP server, scripts, /metrics). People sign in through the GitHub
App's (or an OAuth app's) web flow and get an HttpOnly session cookie; the session lives in Redis,
so it can be revoked, and GitHub's own token is dropped as soon as it has told who signed in. Only
the logins in HARNESS_GITHUB_ALLOWED_USERS get in, and each of them may do what the token may.
"""

import ipaddress
import json
import logging
import secrets
from typing import Annotated
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings

log = logging.getLogger(__name__)

SESSION_COOKIE = "harness_session"
STATE_COOKIE = "harness_oauth_state"
STATE_TTL = 600
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

bearer = HTTPBearer(auto_error=False)


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _local_request(request: Request) -> bool:
    """Sent from this machine to a loopback address, and not by a page of another site.

    The Host check stops DNS rebinding, the Origin check a cross-site form POST from a page the
    user has open. Behind a reverse proxy on the same host the client is the proxy: uvicorn takes
    the real one from X-Forwarded-For, so the proxy must set it (or the server must set a token).
    """
    origin = request.headers.get("origin")
    return (
        _is_loopback(request.client.host if request.client else None)
        and _is_loopback(urlsplit(f"//{request.headers.get('host', '')}").hostname)
        and (origin is None or _is_loopback(urlsplit(origin).hostname))
    )


def github_login_enabled() -> bool:
    return bool(settings.github_client_id)


def _public_origin() -> str:
    url = urlsplit(settings.public_url)
    return f"{url.scheme}://{url.netloc}".lower()


def _same_origin(request: Request) -> bool:
    """A browser sends Origin with every request that changes something: another site's page, which
    the cookie would follow, can't name ours."""
    return request.headers.get("origin", "").lower() == _public_origin()


def _allowed(login: str) -> bool:
    return login.lower() in {u.lower() for u in settings.github_allowed_users}


def _session_key(session_id: str) -> str:
    return f"harness:session:{session_id}"


async def _session(request: Request) -> dict | None:
    """The signed-in person. The allowlist is checked every time: taking a login off it ends the access."""
    session_id = request.cookies.get(SESSION_COOKIE)
    if not (github_login_enabled() and session_id):
        return None
    raw = await request.app.state.redis.get(_session_key(session_id))
    user = json.loads(raw) if raw else None
    return user if user and _allowed(user["login"]) else None


async def require_token(
    request: Request, creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> None:
    """Let the request in, and note in `request.state.actor` who it is for the history."""
    request.state.actor = None
    if settings.api_token and creds and secrets.compare_digest(creds.credentials, settings.api_token):
        return
    if user := await _session(request):
        if request.method not in SAFE_METHODS and not _same_origin(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"open the board at {settings.public_url} to do this")
        request.state.actor = f"github:{user['login']}"
        return
    if github_login_enabled():
        # No exception for local requests: a proxy on this host would make everybody local.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign in with GitHub, or send the API token")
    if settings.api_token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing bearer token")
    # Without a token the API runs agents with a shell for anyone who reaches it: local use only.
    if not _local_request(request):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "HARNESS_API_TOKEN is not set, so only requests from this machine are accepted",
        )


def signed_in(request: Request, _: Annotated[None, Depends(require_token)]) -> str | None:
    return request.state.actor


# `github:<login>` of the person who is signed in; None for the token and local requests.
SignedIn = Annotated[str | None, Depends(signed_in)]


# Open to anyone: this is how one gets in.
router = APIRouter(prefix="/auth")


def _callback_url() -> str:
    return f"{settings.public_url.rstrip('/')}/auth/github/callback"


def _set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name, value, max_age=max_age, httponly=True, samesite="lax",
        secure=_public_origin().startswith("https:"),
    )


@router.get("/me")
async def me(request: Request) -> dict:
    enabled = github_login_enabled()
    user = await _session(request)
    return {
        # Absolute, so that the cookies are set for the host GitHub sends the browser back to.
        "login_url": f"{settings.public_url.rstrip('/')}/auth/github" if enabled else None,
        "user": user["login"] if user else None,
    }


@router.get("/github")
async def github_start() -> RedirectResponse:
    if not github_login_enabled():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "GitHub login is not set up")
    state = secrets.token_urlsafe(32)
    query = {"client_id": settings.github_client_id, "redirect_uri": _callback_url(), "state": state}
    response = RedirectResponse(f"{settings.github_web_url}/login/oauth/authorize?{urlencode(query)}")
    _set_cookie(response, STATE_COOKIE, state, STATE_TTL)
    return response


async def github_user(code: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """The login of whoever GitHub gave `code` to. Neither the code nor the token is logged or kept."""
    async with httpx.AsyncClient(timeout=30, transport=transport, headers={"Accept": "application/json"}) as http:
        resp = await http.post(
            f"{settings.github_web_url}/login/oauth/access_token",
            data={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": code,
                "redirect_uri": _callback_url(),
            },
        )
        resp.raise_for_status()
        data = resp.json()
        if "access_token" not in data:  # GitHub answers 200 to a bad code or secret
            raise ValueError(f"GitHub refused the code: {data.get('error')}")
        resp = await http.get(
            f"{settings.github_api_url}/user", headers={"Authorization": f"Bearer {data['access_token']}"}
        )
        resp.raise_for_status()
    return resp.json()["login"]


def _to_board(error: str = "") -> RedirectResponse:
    query = f"?login_error={error}" if error else ""
    response = RedirectResponse(f"{settings.public_url.rstrip('/')}/board{query}", status.HTTP_303_SEE_OTHER)
    response.delete_cookie(STATE_COOKIE)
    return response


@router.get("/github/callback")
async def github_callback(request: Request, code: str = "", state: str = "") -> RedirectResponse:
    if not github_login_enabled():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "GitHub login is not set up")
    expected = request.cookies.get(STATE_COOKIE, "")
    # Without the state, somebody else's link could sign this browser in as them.
    if not (code and expected and secrets.compare_digest(state.encode(), expected.encode())):
        return _to_board("failed")
    try:
        login = await github_user(code)
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.warning("GitHub login failed: %s", e)
        return _to_board("failed")
    if not _allowed(login):
        log.warning("GitHub login refused: %s is not in HARNESS_GITHUB_ALLOWED_USERS", login)
        return _to_board("denied")
    session_id = secrets.token_urlsafe(32)
    ttl = int(settings.session_ttl_hours * 3600)
    await request.app.state.redis.set(_session_key(session_id), json.dumps({"login": login}), ex=ttl)
    response = _to_board()
    _set_cookie(response, SESSION_COOKIE, session_id, ttl)
    return response


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request) -> Response:
    if not _same_origin(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-site request")
    if session_id := request.cookies.get(SESSION_COOKIE):
        await request.app.state.redis.delete(_session_key(session_id))
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(SESSION_COOKIE)
    return response
