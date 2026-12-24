"""An employee's connectors as MCP servers for its agent. They live in the worker's process (the
SDK carries the calls over its pipe to Claude Code), so credentials never reach the agent."""

import asyncio
import logging
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server

from .config import settings
from .connectors import Connector, Scope, Tool, ToolError, load
from .models import EmployeeRef

log = logging.getLogger(__name__)

TOOL_TIMEOUT_SECONDS = 30
MAX_RESULT = 20_000  # characters: a tool's answer is re-read on every later request

# Loaded on import, so that a misconfigured connector stops the services at startup.
plugins: dict[str, Connector] = load(settings.connectors)


def missing(names: list[str]) -> list[str]:
    return [n for n in names if n not in plugins]


def servers(employee: EmployeeRef) -> tuple[dict[str, McpSdkServerConfig], list[str]]:
    """The employee's MCP servers and the names under which its agent may call their tools."""
    if gone := missing(employee.connectors):
        raise RuntimeError(f"connectors not loaded on this worker (HARNESS_CONNECTORS): {', '.join(gone)}")
    scope = Scope(project=employee.project, employee=employee.slug)
    configs, allowed = {}, []
    for name in dict.fromkeys(employee.connectors):
        tools = plugins[name].tools
        configs[name] = create_sdk_mcp_server(name, tools=[_wrap(name, tool, scope) for tool in tools])
        allowed += [f"mcp__{name}__{tool.name}" for tool in tools]
    return configs, allowed


def _wrap(connector: str, tool: Tool, scope: Scope) -> SdkMcpTool:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
                text = await tool.run(scope, args)
        except ToolError as e:
            return _result(str(e), error=True)
        except Exception as e:
            # Only the type: the text may hold a URL with a token in it.
            log.warning("connector %s: %s failed for %s: %s", connector, tool.name, scope, type(e).__name__)
            return _result(f"{tool.name} failed: {type(e).__name__}", error=True)
        if len(text) > MAX_RESULT:
            text = f"{text[:MAX_RESULT]}\n[{len(text) - MAX_RESULT} more characters left out]"
        return _result(text)

    return SdkMcpTool(tool.name, tool.description, tool.input_schema, handler)


def _result(text: str, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": error}
