import json
import subprocess

from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from app import hooks, verify
from app.api import app
from app.config import settings
from app.execution import task_hooks
from app.models import EmployeeRef, TaskCreate
from app.runner import build_options
from app.store import TaskStore


def hook(**kw) -> hooks.Hook:
    return hooks.Hook(**{"event": "PostToolUse", "matcher": "Edit|Write", "command": "make lint"} | kw)


async def store_with(*items: hooks.Hook) -> TaskStore:
    store = TaskStore(FakeAsyncRedis(decode_responses=True))
    await store.r.set(hooks.KEY, json.dumps([h.model_dump() for h in items]))
    return store


async def test_task_gets_enabled_hooks_only(tmp_path):
    store = await store_with(hook(), hook(command="off", enabled=False))
    got = await task_hooks(store, TaskCreate(prompt="x"), tmp_path, tmp_path)
    assert [h.command for h in got] == ["make lint"]


async def test_employees_and_codex_get_none(tmp_path):
    store = await store_with(hook())
    employee = EmployeeRef.model_construct()
    codex = TaskCreate(prompt="x", model="codex/gpt-5")
    for spec in (codex, TaskCreate(prompt="x").model_copy(update={"employee": employee})):
        assert await task_hooks(store, spec, tmp_path, tmp_path) == []


def test_hooks_reach_claude_code_settings(tmp_path):
    spec = TaskCreate(prompt="x", hooks=[hook(), hook(event="Stop", command="true")])
    for lean in (False, True):
        options = build_options(spec.model_copy(update={"lean_context": lean}), tmp_path, None)
        got = json.loads(options.settings)
        assert got["permissions"]["deny"]
        assert got["hooks"]["PostToolUse"] == [
            {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "make lint", "timeout": 60}]}
        ]
        assert "matcher" not in got["hooks"]["Stop"][0]


def test_sandboxed_hook_passes_stdin_status_and_a_short_environment(tmp_path, monkeypatch):
    # A stand-in for `codex sandbox`: runs what follows `--`, so the shell line itself is tested.
    codex = tmp_path / "codex"
    codex.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
    codex.chmod(0o755)
    monkeypatch.setattr(settings, "codex_binary", str(codex))
    monkeypatch.setattr(settings, "sandbox", True)
    monkeypatch.setattr(settings, "verify_sandbox", True)
    scratch = tmp_path / "scratch dir"
    scratch.mkdir()
    command = verify.hook_command('cat; echo "[$SECRET][$CLAUDE_PROJECT_DIR]"; exit 2', tmp_path, scratch)
    env = {"PATH": "/usr/bin:/bin", "SECRET": "s3cret", "CLAUDE_PROJECT_DIR": "/a b"}
    done = subprocess.run(["/bin/sh", "-c", command], input='{"a":1}', env=env, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (2, '{"a":1}[][/a b]\n'), done.stderr


def test_api():
    # From this machine: without HARNESS_API_TOKEN the API serves only local requests.
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        app.state.store = TaskStore(FakeAsyncRedis(decode_responses=True))
        check_api(client)


def check_api(client):
    assert client.get("/hooks").json() == {"hooks": []}
    body = {"hooks": [hook().model_dump()]}
    assert client.put("/hooks", json=body).status_code == 200
    assert client.get("/hooks").json() == body
    assert client.put("/hooks", json={"hooks": [{"event": "Nope", "command": "x"}]}).status_code == 422
