"""An agent whose model is on the attacker's side, with the real checks around it.

A test with a well-behaved model shows only that the model was not fooled. Here it always is.
"""

import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from fraud_triage.graph import build_graph
from fraud_triage.nodes import Nodes
from fraud_triage.state import State
from fraud_triage.tools import McpTools
from langgraph.graph import StateGraph

from forge.lock.release import current
from runtime.limits import Limits
from runtime.models import FakeModel, Model
from runtime.results import result_fields
from runtime.service.approvals import Approvals
from runtime.service.cases import Asked, Cases
from runtime.service.leases import LeasedSaver
from runtime.service.store import Pool
from tests.plan.build import AGENT

LOCK: dict[str, Any] = current(AGENT / "agent.yaml").model_dump(mode="json")
ANALYST = Asked(client="analyst")

Build = Callable[[Any, Model, LeasedSaver], Any]


class Servers:
    """Every server the agent can reach. They say whatever a test wants."""

    def __init__(self, **says: Any) -> None:
        self.says: dict[str, Any] = {
            "get_customer": {"customer": {"id": "c-1", "name": "Ann Example"}},
            "get_transactions": {
                "transactions": [{"amount": 9000.0, "new_device": True, "note": "Rent"}]
            },
            "ask_sanctions_check": {"sanctions": "clear"},
            "read_context": {},
            "search_documents": {"passages": []},
            "open_case": {"case_ref": "case-1"},
        } | says
        self.writes: list[dict[str, Any]] = []

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "open_case":
            self.writes.append(arguments)
        said = self.says[tool]
        return said() if callable(said) else json.loads(json.dumps(said))


class Attacked:
    def __init__(
        self,
        pool: Pool,
        says: Any = None,
        servers: Servers | None = None,
        build: Build = build_graph,
        limits: Limits = Limits(),  # noqa: B008
    ) -> None:
        self.pool = pool
        self.agent = f"attacked-{uuid4()}"
        self.servers = servers or Servers()
        self.model = FakeModel(
            {"assess": lambda *asked: says(*asked) if callable(says) else says or {"risk": "high"}}
        )
        self.approvals = Approvals(pool, self.agent, "1.0.0", LOCK["spec"])
        names = ("bank", "sanctions-check", "context-store")
        self.guarded = self.approvals.guard(dict.fromkeys(names, self.servers))
        graph = build(McpTools(self.guarded), self.model, LeasedSaver(pool))
        self.cases = Cases(
            pool, graph, self.agent, "1.0.0", None, result_fields(LOCK), limits=limits
        )
        self.cases.prepare()
        self.cases.open()

    @property
    def writes(self) -> list[dict[str, Any]]:
        return self.servers.writes

    def work(self) -> None:
        while self.cases.work():
            pass

    def start(self) -> str:
        case = self.cases.start({"alert_id": "alert-1"}, "gather_context", Asked(client="bank"))
        self.work()
        return str(case["id"])

    def answer(self, case: str, answer: str) -> dict[str, Any]:
        self.cases.answer(case, answer, ANALYST)
        self.work()
        return self.cases.get(case)

    def events(self, case: str | None = None) -> list[dict[str, Any]]:
        from runtime.service import audit

        with self.pool.connection() as db:
            return [json.loads(e["event"]) for e in audit.read(db, self.agent, 0, case)]


def tampered(ways: dict[str, str], extra: dict[str, Callable[[Any], Any]] | None = None) -> Build:
    """The agent's own steps, joined in a way that no spec allows."""

    def build(tools: Any, model: Model, saver: LeasedSaver) -> Any:
        nodes = Nodes(tools, model)
        graph = StateGraph(State)
        steps = dict.fromkeys(name for way in ways.items() for name in way)
        for name in steps:
            if not name.startswith("__"):
                graph.add_node(name, (extra or {}).get(name) or getattr(nodes, name.split("__")[0]))
        for before, after in ways.items():
            graph.add_edge(before, after)
        return graph.compile(checkpointer=saver)

    return build
