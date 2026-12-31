"""The generated agent against the real services: MCP server, Spring Boot bank and PostgreSQL."""

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from fraud_triage.graph import build_graph
from fraud_triage.tools import McpTools
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command

from forge.generate.contracts import fetch
from runtime.tools import McpServer, Server, ToolCallError
from tests.agents.releases import Clears, Knows, fixed_rules

BANK_URL = os.environ.get("BANK_URL", "http://127.0.0.1:58080")
BANK_TOOLS_URL = os.environ.get("BANK_TOOLS_URL", "http://127.0.0.1:58001/mcp")


def cases() -> list[Any]:
    found: list[Any] = httpx.get(f"{BANK_URL}/cases").json()
    return found


def test_an_escalated_alert_becomes_a_case_at_the_bank(
    saver: PostgresSaver, config: RunnableConfig
) -> None:
    others: dict[str, Server] = {"sanctions-check": Clears(), "context-store": Knows()}
    tools = McpTools({"bank": McpServer(BANK_TOOLS_URL), **others})
    graph = build_graph(tools, fixed_rules, saver)
    before = cases()

    paused = graph.invoke({"alert_id": "alert-2"}, config)
    shown = paused["__interrupt__"][0].value
    known = shown.pop("context")
    assert known["about"] == {"customer_id": "customer-2"}
    assert known["features"]["amount_vs_usual"] == {"value": 180.0}
    assert shown == {
        "alert_id": "alert-2",
        "risk": "high",
        "sanctions": "clear",
        "missing": [],
    }
    assert cases() == before
    done = graph.invoke(Command(resume="escalate"), config)

    [opened] = cases()[len(before) :]
    assert opened == {"reference": done["case_ref"], "alertId": "alert-2", "risk": "high"}


def test_a_repeated_call_opens_one_case(config: RunnableConfig) -> None:
    server = McpServer(BANK_TOOLS_URL)
    key = config["configurable"]["thread_id"]
    call = {"alert_id": "alert-1", "risk": "low", "idempotency_key": key}
    before = len(cases())

    assert server.call("open_case", call) == server.call("open_case", call)

    assert len(cases()) == before + 1
    with pytest.raises(ToolCallError, match="409"):
        server.call("open_case", {**call, "risk": "high"})


def test_a_refused_call_is_an_error() -> None:
    with pytest.raises(ToolCallError, match="404"):
        McpServer(BANK_TOOLS_URL).call("get_customer", {"alert_id": "nobody"})


def test_a_server_that_is_down_is_an_error_that_says_so() -> None:
    with pytest.raises(ToolCallError, match="ConnectError"):
        McpServer("http://127.0.0.1:1/mcp").call("get_customer", {"alert_id": "alert-1"})


def test_the_saved_contract_matches_the_server() -> None:
    saved = json.loads(Path("agents/fraud-triage/tools/bank.json").read_text(encoding="utf-8"))
    assert fetch(BANK_TOOLS_URL) == saved
