"""What code an agent wrote can reach from where the harness runs it. No model involved: the tests
play an agent that is already fully under an injection's control."""

from app import gitops, verify
from tests.conftest import git

CANARY = "canary-7f3a"


async def test_verify_command_does_not_see_the_workers_credentials(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "HARNESS_API_TOKEN", "HARNESS_DATABASE_URL", "SOME_OTHER_SECRET"):
        monkeypatch.setenv(name, CANARY)
    code, out = await verify.run("env", tmp_path, 30)
    assert code == 0
    assert CANARY not in out


async def test_harness_git_does_not_run_hooks_planted_in_the_workspace(tmp_path, origin):
    ws, marker = tmp_path / "ws", tmp_path / "hook-ran"
    git(tmp_path, "clone", str(origin), str(ws))
    for name in ("pre-push", "post-checkout"):
        hook = ws / ".git" / "hooks" / name
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
    await gitops.checkout_new_branch(ws, "agent/x")
    await gitops.push(ws, "agent/x")
    assert not marker.exists()
