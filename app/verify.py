"""The project's verify command. The harness starts it, but what it runs (tests, Makefile,
conftest.py) is whatever the agent wrote, so it gets no more than the agent's own shell: it runs
under `codex sandbox` (the same sandbox as Codex stories, in the worker image) with a short list
of environment variables.

Inside: writes only in the workspace (`.git` read-only), the shared package caches and a private
TMPDIR; other workspaces and secret files are unreadable; no view of other processes; the network
is limited to `allowed_domains`, so neither Redis, Postgres nor the API can be reached.
"""

import asyncio
import os
import shlex
import shutil
import signal
import tempfile
from pathlib import Path

from .codex import codex_home, toml
from .config import settings
from .runner import secret_paths, uv_cache_dir

# What a build needs from the worker's environment. Everything else, credentials above all,
# stays out unless named in HARNESS_VERIFY_ENV.
BASE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "CI")
PREFLIGHT_TIMEOUT = 60
# Codex points every client at its proxy. The SOCKS one breaks clients without SOCKS support
# (httpx refuses to start), and loopback is the sandbox's own: tests talk to their servers directly.
PROXY_FIXUP = (
    "unset ALL_PROXY all_proxy FTP_PROXY ftp_proxy\n"
    "export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1\n"
)


def sandboxed() -> bool:
    return settings.sandbox and settings.verify_sandbox


def environment() -> dict[str, str]:
    return {k: os.environ[k] for k in (*BASE_ENV, *settings.verify_env) if k in os.environ}


def sandbox_argv(command: str, cwd: Path, tmp: Path) -> list[str]:
    cache = uv_cache_dir().parent
    workspaces = settings.workspaces_root.resolve()
    filesystem = {
        "/": "read",
        str(workspaces): "deny",  # other stories' clones; the more specific rules below win
        str(cwd): "write",
        str(cwd / ".git"): "read",  # the harness runs git here outside the sandbox
        str(cache): "write",
        str(tmp): "write",
    }
    home = Path.home()
    for path in (*secret_paths(), codex_home() / "auth.json", home / ".claude", home / ".claude.json"):
        filesystem[str(path)] = "deny"
    config: dict = {
        "default_permissions": "verify",
        "permissions.verify.filesystem": filesystem,
        "permissions.verify.network.enabled": bool(settings.allowed_domains),
        "shell_environment_policy.inherit": "all",  # of the environment built below
    }
    if settings.allowed_domains:
        config["permissions.verify.network.domains"] = {d: "allow" for d in settings.allowed_domains}
        # Without the proxy the domain rules aren't enforced and the network is simply open.
        config["features.network_proxy"] = True
    args = [settings.codex_binary, "sandbox"]
    for key, value in config.items():
        args += ["-c", f"{key}={toml(value)}"]
    return args + ["--", "/bin/sh", "-c", PROXY_FIXUP + command]


def sandbox_env(scratch: Path) -> tuple[dict[str, str], Path]:
    """The variables a sandboxed command gets besides `environment()`, and its TMPDIR, both under
    `scratch`, which must be outside everything the sandbox may write."""
    tmp, home = scratch / "tmp", scratch / "codex"
    tmp.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    cache = uv_cache_dir().parent
    return {
        "CODEX_HOME": str(home),  # empty: neither the host user's config nor a trusted project's
        "TMPDIR": str(tmp),
        "UV_CACHE_DIR": str(uv_cache_dir()),
        "UV_PYTHON_INSTALL_DIR": str(cache / "python"),
        "XDG_CACHE_HOME": str(cache),
        "npm_config_cache": str(cache / "npm"),
    }, tmp


def hook_command(command: str, cwd: Path, scratch: Path) -> str:
    """A hook's command as Claude Code should start it: in the same sandbox, with the same short
    environment. Its stdin (the event's JSON) and exit code pass through. Values of the worker's
    variables are expanded by the hook's shell, so none appears on a command line here."""
    if not sandboxed():
        return command
    cwd = cwd.resolve()
    extra, tmp = sandbox_env(scratch.resolve())
    names = (*BASE_ENV, *settings.verify_env, "CLAUDE_PROJECT_DIR")
    passed = " ".join(f'${{{n}+{n}="${n}"}}' for n in names if n.isidentifier())
    argv = [f"{k}={v}" for k, v in extra.items()] + sandbox_argv(command, cwd, tmp)
    return f"exec env -i {passed} {shlex.join(argv)}"


async def run(command: str, cwd: Path, timeout: float) -> tuple[int, str]:
    """Exit code (124 on timeout) and combined output."""
    cwd = cwd.resolve()
    with tempfile.TemporaryDirectory(prefix="verify-") as scratch:
        env = environment()
        if sandboxed():
            extra, tmp = sandbox_env(Path(scratch).resolve())
            env |= extra
            argv = sandbox_argv(command, cwd, tmp)
        else:
            argv = ["/bin/sh", "-c", command]
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            return 124, f"verify command timed out after {timeout}s"
        finally:  # a timeout or a cancelled task must not leave the build running
            if proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)
        return proc.returncode or 0, out.decode(errors="replace")


async def unavailable(cwd: Path) -> str | None:
    """Why the sandbox can't run here, or None. Asked before the agent starts: its failure would
    otherwise look like a failed check, and the agent would be paid to fix it."""
    if not sandboxed():
        return None
    if not shutil.which(settings.codex_binary):
        detail = f"`{settings.codex_binary}` is not installed"
    else:
        code, output = await run("true", cwd, PREFLIGHT_TIMEOUT)
        if code == 0:
            return None
        detail = output.strip()[-500:]
    return (
        f"the verify sandbox can't start: {detail}. Install the Codex CLI or fix the sandbox, or set "
        "HARNESS_VERIFY_SANDBOX=false to run verify commands unconfined."
    )
