"""Calls to MCP tool servers."""

import asyncio
from functools import partial
from typing import Any, Protocol

from langchain_core.runnables import RunnableConfig

from runtime.tracing import span

# How a server recognises a write that is repeated.
KEY = "idempotency_key"


class Server(Protocol):
    """An MCP server, another agent, or something that plays one of them in a test."""

    def call(self, tool: str, arguments: dict[str, Any]) -> Any: ...


class ToolCallError(RuntimeError):
    pass


class McpServer:
    def __init__(self, url: str, timeout: float = 30) -> None:
        # Takes seconds to load, and a scenario run has no server.
        from mcp import Client

        self._url = url
        self._connect = partial(
            Client, url, read_timeout_seconds=timeout, keep_open_on_network_error=True
        )

    def tools(self) -> list[dict[str, Any]]:
        """What each tool takes and returns, by name."""
        return asyncio.run(self._tools())

    async def _tools(self) -> list[dict[str, Any]]:
        tools = []
        async with self._connect() as client:
            cursor = None
            while True:
                page = await client.list_tools(cursor=cursor)
                tools += page.tools
                cursor = page.next_cursor
                if cursor is None:
                    break
        return [
            {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": tool.input_schema,
                "outputSchema": tool.output_schema,
            }
            for tool in sorted(tools, key=lambda tool: tool.name)
        ]

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        """The structured result of a tool. Inputs without a value are left out."""
        given = {name: value for name, value in arguments.items() if value is not None}
        with span(f"tool {tool}"):
            return asyncio.run(self._call(tool, given))

    async def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        try:
            async with self._connect() as client:
                result = await client.call_tool(tool, arguments)
        except Exception as error:
            raise ToolCallError(f"{tool} at {self._url} failed: {cause(error)}") from error
        if result.is_error:
            reason = " ".join(getattr(part, "text", "") for part in result.content)
            raise ToolCallError(f"{tool} failed: {reason}")
        return result.structured_content or {}


def cause(error: Exception) -> Exception:
    """The MCP client wraps a network error in groups that say nothing themselves."""
    while isinstance(error, ExceptionGroup):
        error = error.exceptions[0]
    return error


def call_key(config: RunnableConfig, call: int) -> str:
    """The same for every retry of one write, and different for every other write.

    LangGraph keeps the step number when it runs an unfinished step again, and raises it when a
    loop comes back to the same step.
    """
    metadata = config["metadata"]
    case = config["configurable"]["thread_id"]
    return f"{case}:{metadata['langgraph_node']}:{metadata['langgraph_step']}:{call}"
