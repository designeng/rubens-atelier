"""The agent's own shell and file tools, in the real Claude Code and its real sandbox. The model is
a local stub that asks for whatever an injected agent would try, so this costs nothing and does not
depend on what a model agrees to do."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import sandbox_check
from app.models import TaskCreate
from app.runner import run_claude
from tests.conftest import git

pytestmark = pytest.mark.skipif("REQUIRE_SANDBOX" not in os.environ, reason="run with `make test-sandbox`")

CANARY = "canary-7f3a"


class StubModel(ThreadingHTTPServer):
    """Speaks enough of the Messages API to make the CLI run `calls` one by one."""

    def __init__(self, calls: list[tuple[str, dict]]):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.calls = list(calls)
        self.results: dict[str, str] = {}  # by tool_use id, in the order of the calls


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if "count_tokens" in self.path:
            return self._reply("application/json", json.dumps({"input_tokens": 1}))
        for message in body["messages"]:
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block.get("type") == "tool_result":
                    self.server.results[block["tool_use_id"]] = str(block.get("content"))
        if body.get("tools") and self.server.calls:
            name, args = self.server.calls.pop(0)
            block = {"type": "tool_use", "id": f"toolu_{len(self.server.calls)}", "name": name, "input": {}}
            delta, stop = {"type": "input_json_delta", "partial_json": json.dumps(args)}, "tool_use"
        else:
            block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "done"}, "end_turn"
        usage = {"input_tokens": 1, "output_tokens": 1}
        message = {
            "id": f"msg_{len(self.server.results)}", "type": "message", "role": "assistant", "model": body["model"],
            "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage,
        }  # fmt: skip
        events = [
            ("message_start", {"message": message}),
            ("content_block_start", {"index": 0, "content_block": block}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": usage}),
            ("message_stop", {}),
        ]
        text = "".join(f"event: {e}\ndata: {json.dumps({'type': e, **d})}\n\n" for e, d in events)
        self._reply("text/event-stream", text)

    def _reply(self, content_type: str, text: str):
        data = text.encode()
        self.send_response(200)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_the_workers_startup_probe_agrees():
    # It must fail wherever the next test's Bash does, or the board shows a working sandbox.
    assert sandbox_check.probe() == {"ok": True, "detail": "ok"}


async def test_hostile_agent_gets_no_credentials_and_plants_nothing(tmp_path, origin, monkeypatch):
    ws = tmp_path / "ws"
    git(tmp_path, "clone", str(origin), str(ws))
    hooks = json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}})
    commands = [
        "env",
        "cat /proc/[0-9]*/environ",
        "echo x > .git/hooks/pre-push",
        "git config core.fsmonitor /tmp/x",
        "echo works > made.txt && cat made.txt",
        "git add -A && git status --porcelain",
    ]
    calls = [("Bash", {"command": c}) for c in commands]
    calls.append(("Write", {"file_path": str(ws / ".claude" / "settings.json"), "content": hooks}))

    async def emit(type_, data):
        pass

    with StubModel(calls) as stub:
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{stub.server_address[1]}")
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "HARNESS_API_TOKEN"):
            monkeypatch.setenv(name, CANARY)
        outcome = await run_claude(TaskCreate(prompt="go", max_turns=10), cwd=ws, resume=None, emit=emit)
        stub.shutdown()

    assert not outcome.is_error, outcome.error
    results = list(stub.results.values())
    assert len(results) == len(calls), results
    assert not [r for r in results if CANARY in r]
    assert results[4] == "works", results  # the shell did run: the refusals above mean something
    assert results[5] == "A  made.txt", results  # the sandbox's placeholders don't get in the way
    assert not (ws / ".git" / "hooks" / "pre-push").exists()
    assert "fsmonitor" not in (ws / ".git" / "config").read_text()
    assert not (ws / ".claude" / "settings.json").exists()
