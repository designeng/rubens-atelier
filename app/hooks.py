"""Hooks for coding agents, edited on the board: shell commands Claude Code runs on its own events.

One list for every project, kept in Redis. The worker reads it when a task starts and hands it to
Claude Code (`runner.build_options`). Hooks often run code the agent wrote (`make lint`), so each
command runs in the verify command's sandbox (`verify.hook_command`). Codex runs and virtual
employees don't get them.
"""

from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

router = APIRouter()

KEY = "harness:hooks"
MAX_HOOKS = 50


class Hook(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event: Literal["PreToolUse", "PostToolUse", "Stop", "SessionStart"]
    matcher: str = Field(default="", max_length=200)  # tool names, e.g. `Edit|Write`; empty = all
    command: str = Field(min_length=1, max_length=4000)
    timeout: int = Field(default=60, ge=1, le=600)
    enabled: bool = True


class Hooks(BaseModel):
    hooks: list[Hook] = Field(max_length=MAX_HOOKS)


_list = TypeAdapter(list[Hook])


async def load(redis) -> list[Hook]:
    raw = await redis.get(KEY)
    return _list.validate_json(raw) if raw else []


async def active(redis) -> list[Hook]:
    return [h for h in await load(redis) if h.enabled]


def claude_settings(hooks: list[Hook]) -> dict[str, Any]:
    """The `hooks` section of Claude Code's settings."""
    events: dict[str, list[dict[str, Any]]] = {}
    for h in hooks:
        entry: dict[str, Any] = {"hooks": [{"type": "command", "command": h.command, "timeout": h.timeout}]}
        if h.matcher and h.event in ("PreToolUse", "PostToolUse"):
            entry["matcher"] = h.matcher
        events.setdefault(h.event, []).append(entry)
    return events


@router.get("/hooks")
async def get_hooks(request: Request) -> Hooks:
    return Hooks(hooks=await load(request.app.state.store.r))


@router.put("/hooks")
async def put_hooks(body: Hooks, request: Request) -> Hooks:
    await request.app.state.store.r.set(KEY, _list.dump_json(body.hooks))
    return body
