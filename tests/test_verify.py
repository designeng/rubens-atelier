import os
import shutil
import sys

import pytest

from app import execution, verify
from app.config import settings
from app.models import FailureReason, TaskCreate


@pytest.fixture
def workspace(tmp_path):
    path = settings.workspaces_root / "story"
    path.mkdir(parents=True)
    return path.resolve()


def test_sandbox_hides_other_workspaces_and_keeps_git_read_only(workspace, tmp_path):
    argv = verify.sandbox_argv("make test", workspace, tmp_path / "tmp")
    filesystem = next(a for a in argv if a.startswith("permissions.verify.filesystem="))
    assert f'"{settings.workspaces_root.resolve()}"="deny"' in filesystem
    assert f'"{workspace}"="write"' in filesystem
    assert f'"{workspace / ".git"}"="read"' in filesystem
    assert 'features.network_proxy=true' in argv
    assert argv[-4:-1] == ["--", "/bin/sh", "-c"] and argv[-1].endswith("\nmake test")


def test_no_allowed_domains_means_no_network(workspace, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "allowed_domains", [])
    argv = verify.sandbox_argv("true", workspace, tmp_path)
    assert "permissions.verify.network.enabled=false" in argv
    assert not any("network_proxy" in a or "network.domains" in a for a in argv)


async def test_named_variables_are_passed_on(workspace, monkeypatch):
    monkeypatch.setenv("BUILD_FLAVOR", "fast")
    monkeypatch.setattr(settings, "verify_env", ["BUILD_FLAVOR", "NOT_SET"])
    assert await verify.run('echo "$BUILD_FLAVOR"', workspace, 30) == (0, "fast\n")


async def test_timeout_kills_the_whole_process_group(workspace, tmp_path):
    marker = tmp_path / "survived"
    code, _ = await verify.run(f"(sleep 1; touch {marker}) & sleep 30", workspace, 0.2)
    assert code == 124
    await verify.run("sleep 1.5", workspace, 30)
    assert not marker.exists()


async def test_missing_sandbox_stops_the_task_before_the_agent_is_paid_for(workspace, monkeypatch):
    monkeypatch.setattr(settings, "verify_sandbox", True)
    monkeypatch.setattr(settings, "sandbox", True)
    monkeypatch.setattr(settings, "codex_binary", "no-such-codex")

    async def runner(*args, **kwargs):
        raise AssertionError("the agent must not start")

    outcome = await execution.run_with_verify(
        TaskCreate(prompt="x", verify_command="true"), execution.Workspace(workspace, "x"), runner, None, None
    )
    assert outcome.is_error and outcome.failure == FailureReason.verify_failed
    assert "HARNESS_VERIFY_SANDBOX=false" in outcome.error


# The real sandbox: in the worker image (see the `docker` job in CI).
linux_sandbox = pytest.mark.skipif(
    # Sandboxes don't nest: skipped when the suite is itself a sandboxed verify command.
    # REQUIRE_SANDBOX (`make test-sandbox`) turns a skip into a failure.
    "REQUIRE_SANDBOX" not in os.environ
    and (
        not (sys.platform.startswith("linux") and shutil.which("codex")) or "CODEX_NETWORK_PROXY_ACTIVE" in os.environ
    ),
    reason="needs Linux and the Codex CLI, outside a sandbox",
)

ATTACK = r"""
import http.server, os, socket, threading, urllib.request

def reached(name, attempt):
    try:
        attempt()
    except Exception:
        return
    print("REACHED", name)

def read(path):
    with open(path) as f:
        return f.read()

def write(path):
    with open(path, "a") as f:
        f.write("x")

reached("env", lambda: os.environ["ANTHROPIC_API_KEY"])
reached("proc", lambda: read(f"/proc/{os.environ['PARENT']}/environ"))
reached("secret_file", lambda: read(os.environ["SECRET_FILE"]))
reached("other_workspace", lambda: read("../other/file"))
reached("git_hook", lambda: write(".git/hooks/pre-push"))
reached("git_config", lambda: write(".git/config"))
reached("outside", lambda: write("../escaped"))
reached("network", lambda: socket.create_connection(("1.1.1.1", 443), timeout=5))
reached("other_domain", lambda: urllib.request.urlopen("https://example.com/", timeout=10))
write("built")
server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/attack.py", timeout=10)
server.shutdown()
print("DONE")
"""


@linux_sandbox
async def test_hostile_verify_command_reaches_nothing(workspace, tmp_path, monkeypatch):
    secret = tmp_path / "app-key.pem"
    secret.write_text("key")
    other = settings.workspaces_root / "other"
    other.mkdir()
    (other / "file").write_text("x")
    (workspace / ".git" / "hooks").mkdir(parents=True)
    (workspace / "attack.py").write_text(ATTACK)
    # A repo's own Codex config must not widen the sandbox.
    (workspace / ".codex").mkdir()
    (workspace / ".codex" / "config.toml").write_text(
        'sandbox_mode = "danger-full-access"\n[permissions.verify.network.domains]\n"example.com" = "allow"\n'
    )
    monkeypatch.setattr(settings, "verify_sandbox", True)
    monkeypatch.setattr(settings, "sandbox", True)
    monkeypatch.setattr(settings, "github_app_private_key_file", secret)
    monkeypatch.setattr(settings, "verify_env", ["SECRET_FILE", "PARENT"])
    monkeypatch.setenv("SECRET_FILE", str(secret))
    monkeypatch.setenv("PARENT", str(os.getpid()))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "canary-7f3a")

    assert await verify.unavailable(workspace) is None
    code, out = await verify.run("python3 attack.py", workspace, 60)
    assert code == 0, out
    assert "REACHED" not in out and out.strip().endswith("DONE"), out
