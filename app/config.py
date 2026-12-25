import base64
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)


def webhook_key(secret: str) -> bytes:
    """The HMAC key of a Standard Webhooks secret: base64, with or without the `whsec_` prefix."""
    return base64.b64decode(secret.removeprefix("whsec_"), validate=True)


class Settings(BaseSettings):
    # The runner blanks HARNESS_* for agents (the SDK can only override env vars, not delete
    # them), so an empty variable must behave as unset.
    model_config = SettingsConfigDict(
        env_prefix="HARNESS_", env_file=".env", extra="ignore", env_ignore_empty=True,
        hide_input_in_errors=True,  # a validation error would print tokens into the logs
    )

    redis_url: str = "redis://localhost:6379/0"
    # Durable factory state: projects, work items, runs, artifacts, human requests.
    database_url: str = "postgresql+asyncpg://harness:harness@localhost:5432/harness"
    workflows_dir: Path = ROOT / "workflows"
    prompts_dir: Path = ROOT / "prompts"
    # Agent/action steps with no progress for this long are re-enqueued by the reconciler.
    step_stale_seconds: int = 600
    # An agent step whose worker died mid-run continues its session in a new run this many
    # times per item state; one more crash ends the step with `restart_limit`.
    restart_limit: int = 3

    # Scheduler: how many agents run at once and how they pace subscription usage.
    # Celery worker concurrency must be at least max_agents (actions need a few more).
    max_agents: int = 4
    max_agents_per_project: int = 2
    # Utilization (0..1) of a subscription window at which dispatch drops to one agent / stops.
    quota_throttle_at: float = 0.8
    quota_pause_at: float = 0.95
    # Weekly windows may be used up to the elapsed share of the week plus this slack.
    quota_pace_slack: float = 0.1
    # A dispatched step that hasn't started its agent within this time gives its slot back.
    dispatch_ttl_seconds: int = 1800
    # How often check states (CI, merge) are polled when GitHub webhooks are off.
    checks_poll_seconds: int = 30
    # Secret of the GitHub webhook (POST /github/webhook). Set = webhooks on: events trigger
    # the checks and polling slows down to `checks_fallback_poll_seconds`. Empty = endpoint off.
    github_webhook_secret: str = ""
    # Polling with webhooks on: catches lost deliveries and time-based verdicts (no_checks, timeout).
    checks_fallback_poll_seconds: int = 300
    # Outgoing webhook (see app/notify.py): POSTed to when a story waits for a person or finishes.
    # Empty = off. Signed with the secret (base64, e.g. `openssl rand -base64 32`), which is required.
    notify_webhook_url: str = ""
    notify_webhook_secret: str = ""
    # Channels that write to people about the same events (JSON list; see app/channels/): "whatsapp",
    # "telegram" or a dotted module of your own. Each reads its own HARNESS_<NAME>_* settings.
    notify_channels: list[str] = []
    # Connectors virtual employees may be given (JSON list; see app/connectors/): "knowledge", "mail"
    # or a dotted module of your own. Each reads its own HARNESS_<NAME>_* settings.
    connectors: list[str] = []
    # An action an employee proposed can be approved for this long.
    action_ttl_hours: float = Field(default=24, gt=0)
    # Chats with virtual employees (python -m app.chat): turns at once, on top of max_agents, and what
    # one turn may take.
    chat_max_agents: int = 2
    chat_max_turns: int = 20
    chat_max_budget_usd: float = 1.0
    chat_timeout_seconds: int = 600
    # Bearer token for the HTTP API. Empty = only requests from this machine (loopback client,
    # loopback Host, no foreign Origin) are accepted: enough for local dev, set it anywhere else.
    api_token: str = ""
    # Sign-in to the board with GitHub, next to the token: the client id and secret of the GitHub App
    # (or of an OAuth app) whose callback URL is <public_url>/auth/github/callback. Empty = off. Only
    # the allowed logins get in, and each of them may do everything. Only with an https public_url.
    github_client_id: str = ""
    github_client_secret: str = ""
    github_allowed_users: list[str] = []
    github_web_url: str = "https://github.com"
    # Where people open the board for GitHub sign-in: scheme and host.
    public_url: str = "http://localhost:8000"
    session_ttl_hours: float = Field(default=168, gt=0)
    # Where the MCP server (python -m app.mcp_server) reaches the HTTP API; it sends `api_token`.
    api_url: str = "http://localhost:8000"
    # Encrypts the secrets saved on the board (now: the Telegram bot token) in the database; 32 bytes in
    # base64 (openssl rand -base64 32). Empty = nothing can be saved there. Same value in every process.
    secrets_key: str = ""

    # Board terminal: run shell commands in a story's workspace. Remote code execution, so it
    # is off by default and refused unless `api_token` is set.
    terminal_enabled: bool = False
    terminal_timeout_seconds: int = 120

    workspaces_root: Path = Path("./workspaces")
    # Hourly, remove the workspaces of finished stories and tasks (and of deleted ones) that are
    # older than this many hours. 0 = never; failed and cancelled ones are always left alone.
    workspace_ttl_hours: float = 0
    worker_concurrency: int = 2
    # Worker refreshes the lease every lease_ttl/3 seconds; a task whose lease
    # expired is considered orphaned (worker crashed) and gets marked failed.
    lease_ttl_seconds: int = 30
    task_timeout_seconds: int = 60 * 60
    # How long finished tasks and their event logs stay in Redis.
    result_ttl_seconds: int = 7 * 24 * 3600
    events_maxlen: int = 20_000

    # Defaults for agent runs; each can be overridden per task.
    default_model: str = "claude-sonnet-5-5"
    # Offered by the board's model picker on a story (JSON list); any model id is still accepted.
    models: list[str] = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"]
    default_permission_mode: str = "acceptEdits"
    default_allowed_tools: list[str] = ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]
    # Bash is allowed only for commands starting with one of these prefixes (JSON list, e.g.
    # ["uv run", "pytest", "git status"]); anything else is denied. Empty = any command.
    bash_allowed_commands: list[str] = []
    # Run the agent's Bash in Claude Code's OS sandbox: writes confined to the workspace, no
    # unsandboxed escape hatch. Needs bubblewrap/socat on Linux. On by default: without it Bash
    # ignores the secret-file read rules and can read .env, /proc/1/environ and process argv.
    sandbox: bool = True
    # Hosts the agent's shell may reach, for Claude and Codex alike (JSON list): an exact host, or
    # `*.example.com` for its subdomains. Anything else is blocked; empty = no network at all.
    # Only applies under the sandbox. The default covers cloning and package installs.
    allowed_domains: list[str] = [
        "github.com",
        "*.github.com",
        "*.githubusercontent.com",
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
    ]
    # Start agents with as little context as possible: a short system prompt instead of Claude
    # Code's preset, no CLAUDE.md or skills preloaded (the agent reads the repo's docs itself when
    # it needs them). Can be overridden per task. Any agent gets only the allowed tools' definitions.
    lean_context: bool = False
    # A workflow state with `resume` continues the role's session only while its last request read
    # at most this many tokens; past it the visit starts a new session from the artifacts. Every
    # request re-reads the whole session, so a long one costs more per turn than a fresh start.
    # Work cut short (turn limit, lost worker, subscription limit) always continues. 0 = no limit.
    resume_max_context_tokens: int = 60_000
    default_max_turns: int = 50
    default_max_budget_usd: float = 5.0
    default_verify_attempts: int = 2
    verify_timeout_seconds: int = 30 * 60
    # Verify commands run what the agent wrote, so they are sandboxed too (app/verify.py, needs the
    # Codex CLI). Has no effect with `sandbox` off.
    verify_sandbox: bool = True
    # Extra environment variables a verify command gets (JSON list of names); by default only the
    # basics (PATH, HOME, locale).
    verify_env: list[str] = []

    # Other providers, chosen by the model id's prefix (see app/providers.py).
    # `openrouter/<slug>` runs Claude Code against OpenRouter.
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api"
    # `codex/<model>` runs the Codex CLI. No key = the CLI's saved login (`codex login`).
    codex_api_key: str = ""
    codex_binary: str = "codex"

    # GitHub issue workflow. The token needs contents, issues and pull-requests write
    # access; it is used only by the harness (clone/push/API), never exposed to the agent.
    github_token: str = ""
    github_api_url: str = "https://api.github.com"
    # GitHub App: per-project access to selected repositories via short-lived installation
    # tokens. The private key is a PEM (literal "\n" is accepted) or a path to one.
    # Projects without an installation fall back to `github_token`.
    github_app_id: str = ""
    github_app_slug: str = ""
    github_app_private_key: str = ""
    github_app_private_key_file: Path | None = None
    git_author_name: str = "claude-agent"
    git_author_email: str = "claude-agent@users.noreply.github.com"
    # Repos polled by celery beat for issues carrying `issue_label`. Empty = polling off.
    issue_repos: list[str] = []
    issue_label: str = "agent"
    issue_poll_seconds: int = 300
    mail_check_seconds: int = Field(default=60, ge=10)  # how often new mail is looked for, without a model
    # Default verify command for issue tasks when the request doesn't set one.
    issue_verify_command: str = ""

    @model_validator(mode="after")
    def _check_github_login(self) -> "Settings":
        if self.github_client_id and not (self.github_client_secret and self.github_allowed_users):
            raise ValueError(
                "HARNESS_GITHUB_CLIENT_ID needs HARNESS_GITHUB_CLIENT_SECRET and HARNESS_GITHUB_ALLOWED_USERS"
            )
        url = urlsplit(self.public_url)
        if self.github_client_id and not (url.scheme == "https" and url.netloc):
            raise ValueError("GitHub login works only over HTTPS: set HARNESS_PUBLIC_URL to https://<host>")
        return self

    @model_validator(mode="after")
    def _check_secrets_key(self) -> "Settings":
        if self.secrets_key:
            try:
                Fernet(self.secrets_key)
            except ValueError:
                raise ValueError("HARNESS_SECRETS_KEY must be 32 bytes in base64 (openssl rand -base64 32)") from None
        return self

    @model_validator(mode="after")
    def _check_notify_webhook(self) -> "Settings":
        if self.notify_webhook_url:
            try:
                key = webhook_key(self.notify_webhook_secret)
            except ValueError:
                key = b""
            if not key:
                raise ValueError(
                    "HARNESS_NOTIFY_WEBHOOK_URL needs HARNESS_NOTIFY_WEBHOOK_SECRET in base64 (openssl rand -base64 32)"
                )
        return self


def _explain(exc: SettingsError | ValidationError) -> str:
    """Which variables are wrong and how to fix them. Never the values: they may be secrets."""
    if isinstance(exc, ValidationError):
        problems = []
        for error in exc.errors():
            name = f"HARNESS_{str(error['loc'][0]).upper()}: " if error["loc"] else ""
            problems.append(f"  {name}{error['msg']}")
    else:
        # pydantic-settings names the field only in the message; it raises this for a value that is not JSON.
        field = re.search(r'field "(\w+)"', str(exc))
        name = f"HARNESS_{field[1].upper()}" if field else "a variable"
        problems = [
            f"  {name}: not valid JSON. In .env wrap a list in single quotes: {name}='[\"a\",\"b\"]'"
        ]
    return "\n".join(["invalid settings (check .env and the environment):", *problems])


def restrict_env_files() -> None:
    """Leave .env, which holds tokens and keys, readable and writable by its owner alone."""
    for path in {ROOT / ".env", Path(".env").resolve()}:
        try:
            info = path.stat()
            if info.st_uid == os.geteuid() and info.st_mode & 0o077:
                path.chmod(0o600)
                log.warning("%s was accessible to other users: its mode is now 600", path)
        except FileNotFoundError:
            pass
        except OSError as e:  # e.g. mounted read-only
            log.warning("could not restrict access to %s: %s", path, e.strerror)


def load_settings() -> Settings:
    restrict_env_files()
    try:
        return Settings()
    except (SettingsError, ValidationError) as exc:
        raise SystemExit(_explain(exc)) from None


settings = load_settings()
