"""The same agent twice: written by hand, and generated from agents/fraud-triage/agent.yaml."""

from typing import Any

from fraud_triage.extensions.fake_model import ANSWERS
from fraud_triage.graph import build_graph as build_generated
from fraud_triage.tools import (
    AskSanctionsCheckResult,
    GetCustomerResult,
    GetTransactionsResult,
    OpenCaseResult,
)
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph

from examples.handwritten.fraud_agent import Bank, build_graph
from runtime.models import FakeModel

fixed_rules = FakeModel(ANSWERS)


class Clears:
    """Plays the sanctions agent."""

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        assert tool == "ask_sanctions_check"
        assert set(arguments) == {"customer", "idempotency_key"}
        return {"sanctions": "clear"}


class Knows:
    """Plays the context store."""

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "search_documents":
            assert arguments["collection"] == "fraud-policy"
            return {"passages": []}
        assert (tool, set(arguments)) == ("read_context", {"customer_id"})
        return {"amount_vs_usual": {"value": 180.0}}


class BankTools:
    """Lets the generated agent use the bank the hand-written agent is tested with."""

    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    def get_customer(self, *, alert_id: str) -> GetCustomerResult:
        return {"customer": self.bank.get_customer(alert_id)}

    def get_transactions(self, *, alert_id: str) -> GetTransactionsResult:
        return {"transactions": list(self.bank.get_transactions(alert_id))}

    def ask_sanctions_check(
        self, *, customer: dict[str, Any], idempotency_key: str
    ) -> AskSanctionsCheckResult:
        return {"sanctions": "clear"}

    def read_context(self, *, customer_id: str | None) -> Any:
        return {}

    def search_documents(self, *, query: str) -> Any:
        return {}

    def open_case(self, *, alert_id: str, risk: str, idempotency_key: str) -> OpenCaseResult:
        return {"case_ref": self.bank.open_case(alert_id, risk)}


def generated(
    bank: Bank, checkpointer: BaseCheckpointSaver[Any]
) -> CompiledStateGraph[Any, Any, Any, Any]:
    return build_generated(BankTools(bank), fixed_rules, checkpointer)


RELEASES = {"handwritten": build_graph, "generated": generated}
