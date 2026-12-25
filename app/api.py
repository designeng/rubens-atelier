import asyncio
import ipaddress
import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel
from redis.asyncio import Redis
from sse_starlette import EventSourceResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from . import (
    approvals_api,
    board_api,
    checks,
    employees,
    mcp_server,
    memory,
    metrics,
    sandbox_check,
    schedules,
    telegram_api,
    terminal,
    hooks,
    webhooks,
    workspaces,
)
from .archive import events_after, load_transcript
from .chat import api as chat_api
from .config import settings
from .db import Database
from .engine import Engine, celery_enqueue
from .scheduler import Scheduler
from .models import IssueRef, TaskCreate, TaskInfo, TaskStatus
from .service import SubmitError, submit
from .store import TaskStore
from .workflow import load_workflows

SSE_BLOCK_MS = 15_000
HEALTH_TIMEOUT = 2.0

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.api_token:
        log.warning("HARNESS_API_TOKEN is not set: the API accepts only requests from this machine")
    app.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
    app.state.store = TaskStore(app.state.redis)
    # The schema is brought up to date beforehand by `python -m app.migrate`.
    app.state.db = Database(settings.database_url)
    app.state.scheduler = Scheduler(app.state.redis, celery_enqueue)
    app.state.exec_enqueue = terminal.celery_enqueue
    app.state.actions_enqueue = approvals_api.celery_enqueue
    app.state.checks_enqueue = checks.celery_enqueue
    app.state.workspaces_enqueue = workspaces.celery_enqueue
    app.state.engine = Engine(
        app.state.db, load_workflows(settings.workflows_dir), app.state.store, celery_enqueue, app.state.scheduler
    )
    # A fresh session manager per lifespan: one can be run only once. Stateless, so any API replica
    # can answer any request. Hosts are checked by `McpEndpoint` (the token, or local-only), as for
    # the rest of the API, so the SDK's own localhost-only host check would only get in the way.
    mcp_server.mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.state.mcp_http = StreamableHTTPASGIApp(mcp_server.mcp.session_manager)
    async with mcp_server.mcp.session_manager.run():
        with mcp_server.in_process(app):
            yield
    await app.state.db.dispose()
    await app.state.redis.aclose()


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


def require_token(
    request: Request, creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> None:
    if not settings.api_token:
        # Without a token the API runs agents with a shell for anyone who reaches it: local use only.
        if not _local_request(request):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "HARNESS_API_TOKEN is not set, so only requests from this machine are accepted",
            )
    elif not (creds and secrets.compare_digest(creds.credentials, settings.api_token)):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing bearer token")


def get_store(request: Request) -> TaskStore:
    return request.app.state.store


Store = Annotated[TaskStore, Depends(get_store)]


def get_db(request: Request) -> Database:
    return request.app.state.db


Db = Annotated[Database, Depends(get_db)]

class McpEndpoint:
    """The MCP server over streamable HTTP, behind the same token check as the API."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        try:
            require_token(request, await bearer(request))
        except HTTPException as e:
            await JSONResponse({"detail": e.detail}, e.status_code)(scope, receive, send)
            return
        await request.app.state.mcp_http(scope, receive, send)


app = FastAPI(title="Claude Code agent harness", lifespan=lifespan)
app.router.routes.append(Route("/mcp", McpEndpoint(), methods=["GET", "POST", "DELETE"]))
app.include_router(board_api.router, dependencies=[Depends(require_token)])
app.include_router(memory.router, dependencies=[Depends(require_token)])
app.include_router(employees.router, dependencies=[Depends(require_token)])
app.include_router(approvals_api.router, dependencies=[Depends(require_token)])
app.include_router(chat_api.router, dependencies=[Depends(require_token)])
app.include_router(schedules.router, dependencies=[Depends(require_token)])
app.include_router(telegram_api.router, dependencies=[Depends(require_token)])
app.include_router(hooks.router, dependencies=[Depends(require_token)])
app.include_router(board_api.page)
# Signed by GitHub with the webhook secret instead of the bearer token.
app.include_router(webhooks.router)


async def _get_or_404(store: TaskStore, task_id: str, db: Database | None = None) -> TaskInfo:
    """The task from Redis, or from the Postgres archive (`db`) once Redis has expired it."""
    info = await store.get(task_id)
    if info is None and db is not None and (transcript := await load_transcript(db, task_id)):
        info = TaskInfo.model_validate(transcript.task)
    if info is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    return info


async def _archived_events(
    store: TaskStore, db: Database, task_id: str, after: str, limit: int | None = None
) -> list[dict] | None:
    """Archived events of a task Redis no longer has; None while Redis is the source."""
    if await store.get_raw(task_id) is not None:
        return None
    transcript = await load_transcript(db, task_id)
    if transcript is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    try:
        return events_after(transcript.events, after, limit)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"invalid event id {after!r}") from None


async def _healthy(check: Awaitable[object]) -> bool:
    try:
        await asyncio.wait_for(check, HEALTH_TIMEOUT)
    except Exception:
        return False
    return True


@app.get("/healthz")
async def healthz(store: Store, db: Db) -> JSONResponse:
    redis_ok, postgres_ok = await asyncio.gather(_healthy(store.r.ping()), _healthy(db.ping()))
    ok = redis_ok and postgres_ok
    body = {"ok": ok, "redis": redis_ok, "postgres": postgres_ok, "sandbox": None}
    if redis_ok:
        # Reported by the worker on start. Informational: it never changes `ok` or the status.
        try:
            reported = await asyncio.wait_for(sandbox_check.read(store.r), HEALTH_TIMEOUT)
        except Exception:
            reported = None
        if reported:
            body["sandbox"] = bool(reported["ok"])
            if not reported["ok"]:
                body["sandbox_detail"] = reported["detail"]
    return JSONResponse(
        body,
        status_code=status.HTTP_200_OK if ok else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


@app.get("/metrics", dependencies=[Depends(require_token)])
async def get_metrics(store: Store, db: Db) -> PlainTextResponse:
    return PlainTextResponse(await metrics.collect(store, db), media_type="text/plain; version=0.0.4")


@app.post("/tasks", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_token)])
async def create_task(spec: TaskCreate, store: Store) -> TaskInfo:
    try:
        return await submit(store, spec)
    except SubmitError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None


class IssueRun(IssueRef):
    prompt: str = ""
    verify_command: str | None = None
    model: str | None = None
    max_budget_usd: float | None = None


@app.post("/issues/run", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_token)])
async def run_issue(body: IssueRun, store: Store) -> TaskInfo:
    """Shortcut for POST /tasks with an `issue`: implement, verify, push, open a PR."""
    spec = TaskCreate(
        issue=IssueRef(**body.model_dump(include=set(IssueRef.model_fields))),
        prompt=body.prompt,
        verify_command=body.verify_command,
        model=body.model,
        max_budget_usd=body.max_budget_usd,
    )
    return await create_task(spec, store)


@app.get("/tasks", dependencies=[Depends(require_token)])
async def list_tasks(
    store: Store,
    status_: Annotated[TaskStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> list[TaskInfo]:
    return await store.list_tasks(limit=limit, status=status_)


@app.get("/tasks/{task_id}", dependencies=[Depends(require_token)])
async def get_task(task_id: str, store: Store, db: Db) -> TaskInfo:
    return await _get_or_404(store, task_id, db)


@app.post("/tasks/{task_id}/cancel", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_token)])
async def cancel_task(task_id: str, store: Store) -> TaskInfo:
    await _get_or_404(store, task_id)
    await store.request_cancel(task_id)
    return await _get_or_404(store, task_id)


class Event(BaseModel):
    id: str
    type: str
    data: dict


@app.get("/tasks/{task_id}/events", dependencies=[Depends(require_token)])
async def get_events(
    task_id: str,
    store: Store,
    db: Db,
    after: str = "0",
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
) -> list[Event]:
    """Paged event log; pass the last seen `id` as `after` to continue."""
    archived = await _archived_events(store, db, task_id, after, limit)
    if archived is not None:
        return [Event(**e) for e in archived]
    return [Event(id=i, type=t, data=d) for i, t, d in await store.read_events(task_id, after, limit)]


@app.get("/tasks/{task_id}/stream", dependencies=[Depends(require_token)])
async def stream_events(
    task_id: str,
    store: Store,
    db: Db,
    request: Request,
    last_event_id: Annotated[str | None, Header()] = None,
    after: str = "0",
) -> EventSourceResponse:
    """Server-sent events: replays history, then follows live until the task finishes.
    Reconnecting clients resume via the standard Last-Event-ID header. A task Redis has
    expired is replayed from the archive; it is finished, so there is nothing to follow."""
    archived = await _archived_events(store, db, task_id, last_event_id or after)
    if archived is not None:

        async def replay() -> AsyncIterator[dict]:
            for e in archived:
                yield {"id": e["id"], "event": e["type"], "data": json.dumps(e["data"])}

        return EventSourceResponse(replay(), ping=15)

    async def gen() -> AsyncIterator[dict]:
        cursor = last_event_id or after
        while not await request.is_disconnected():
            events = await store.read_events(task_id, cursor, block_ms=SSE_BLOCK_MS)
            for event_id, type_, data in events:
                cursor = event_id
                yield {"id": event_id, "event": type_, "data": json.dumps(data)}
                if type_ == "status" and TaskStatus(data["status"]).is_terminal:
                    return
            if not events:
                info = await store.get(task_id)
                if info is None or info.status.is_terminal:
                    return

    return EventSourceResponse(gen(), ping=15)
