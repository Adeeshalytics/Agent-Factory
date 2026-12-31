"""Lets other agents start and follow cases as tools, over MCP.

There is no tool that answers a question a case waits at. That is for a person.
"""

import json
from typing import Any
from uuid import uuid4

from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.concurrency import run_in_threadpool

from runtime.service.front import Front
from runtime.service.problems import Refused
from runtime.service.signin import Caller
from runtime.tools import KEY

CASE = {"type": "object", "properties": {"case": {"type": "string"}}, "required": ["case"]}


def session_manager(front: Front) -> StreamableHTTPSessionManager:
    async def list_tools(_: Any, __: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=await run_in_threadpool(_tools, front))

    async def call_tool(
        context: ServerRequestContext[Any, Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        assert context.request is not None
        caller, given = context.request.state.caller, params.arguments or {}
        try:
            found = await run_in_threadpool(_call, front, caller, params.name, dict(given))
        except Refused as error:
            text = types.TextContent(type="text", text=f"{error} ({error.code})")
            return types.CallToolResult(content=[text], is_error=True)
        text = types.TextContent(type="text", text=json.dumps(found, ensure_ascii=False))
        return types.CallToolResult(content=[text], structured_content=found)

    server = Server("agent", on_list_tools=list_tools, on_call_tool=call_tool)
    # Every request carries a token, so a page in a browser cannot use this behind its user's back.
    return StreamableHTTPSessionManager(server, json_response=True, stateless=True)


def _tools(front: Front) -> list[types.Tool]:
    contract = front.contract()
    takes = contract["inputSchema"]
    start = {
        **takes,
        "properties": {
            **takes["properties"],
            KEY: {
                "type": "string",
                "minLength": 1,
                "maxLength": 255,
                "description": "The same again if the call is repeated, so that it counts once",
            },
        },
        "required": [*takes["required"], KEY],
    }
    case = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "status": {
                "type": "string",
                "enum": ["cancelled", "failed", "finished", "paused", "running"],
            },
            "step": {"type": ["string", "null"]},
            "release": {"type": "string"},
            "question": {"type": "object"},
            "result": contract["outputSchema"],
            "reason": {"type": "string"},
            "cancelling": {"type": "boolean"},
        },
        "required": ["id", "status", "step", "release"],
    }
    does = contract["description"]
    return [
        types.Tool(
            name="start_case",
            description=f"{does} Starts a case and returns at once. Follow it with get_case.",
            input_schema=start,
            output_schema=case,
        ),
        types.Tool(
            name="get_case",
            description="The status of a case. If it is paused, a person has to answer.",
            input_schema=CASE,
            output_schema=case,
        ),
        types.Tool(
            name="cancel_case",
            description="Stop a case for good.",
            input_schema=CASE,
            output_schema=case,
        ),
    ]


def _call(front: Front, caller: Caller, tool: str, given: dict[str, Any]) -> dict[str, Any]:
    if tool == "start_case":
        key = given.pop(KEY, None)
        if not isinstance(key, str) or not 0 < len(key) <= 255:
            raise Refused(422, f"{KEY} must have 1 to 255 characters")
        return front.start(caller, given, key)
    case = given.get("case")
    if not isinstance(case, str):
        raise Refused(422, "name the case")
    if tool == "get_case":
        return front.get(caller, case)
    if tool == "cancel_case":
        return front.act(caller, case, "cancel", uuid4().hex)
    raise Refused(404, f"there is no tool {tool}")
