"""A fraud-alert agent written by hand. All data is synthetic."""

from typing import Any, Literal, Protocol, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

Risk = Literal["low", "medium", "high"]
Decision = Literal["clear", "escalate"]

LARGE_AMOUNT = 1000.0


class Transaction(TypedDict):
    amount: float
    new_device: bool


class FraudState(TypedDict, total=False):
    alert_id: str
    customer: dict[str, Any]
    transactions: list[Transaction]
    risk: Risk
    decision: Decision
    case_ref: str


class Bank(Protocol):
    def get_customer(self, alert_id: str) -> dict[str, Any]: ...

    def get_transactions(self, alert_id: str) -> list[Transaction]: ...

    def open_case(self, alert_id: str, risk: str) -> str: ...


class FakeBank:
    def __init__(self) -> None:
        self.opened: list[dict[str, str]] = []

    def get_customer(self, alert_id: str) -> dict[str, Any]:
        return {"id": "customer-1", "name": "Sample Customer"}

    def get_transactions(self, alert_id: str) -> list[Transaction]:
        return [{"amount": 5000.0, "new_device": False}, {"amount": 40.0, "new_device": False}]

    def open_case(self, alert_id: str, risk: str) -> str:
        self.opened.append({"alert_id": alert_id, "risk": risk})
        return f"case-{len(self.opened)}"


def score_risk(transactions: list[Transaction]) -> Risk:
    signals = [
        any(t["amount"] >= LARGE_AMOUNT for t in transactions),
        any(t["new_device"] for t in transactions),
    ]
    levels: list[Risk] = ["low", "medium", "high"]
    return levels[sum(signals)]


class Steps:
    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    def gather_context(self, state: FraudState) -> FraudState:
        return {
            "customer": self.bank.get_customer(state["alert_id"]),
            "transactions": self.bank.get_transactions(state["alert_id"]),
        }

    def assess(self, state: FraudState) -> FraudState:
        return {"risk": score_risk(state["transactions"])}

    def analyst_check(self, state: FraudState) -> FraudState:
        # Runs again from the top on resume, so nothing may be written here.
        # The schema refuses a wrong answer before LangGraph saves it. Checking afterwards is too
        # late: the saved answer is replayed on every resume, and the case can never be answered.
        allowed: Any = Decision
        decision = interrupt(
            {"alert_id": state["alert_id"], "risk": state["risk"]}, response_schema=allowed
        )
        return {"decision": decision}

    def open_case(self, state: FraudState) -> FraudState:
        return {"case_ref": self.bank.open_case(state["alert_id"], state["risk"])}


def route_decision(state: FraudState) -> str:
    return "open_case" if state["decision"] == "escalate" else END


def build_graph(
    bank: Bank, checkpointer: BaseCheckpointSaver[Any]
) -> CompiledStateGraph[Any, Any, Any, Any]:
    steps = Steps(bank)
    graph = StateGraph(FraudState)
    graph.add_node("gather_context", steps.gather_context)
    graph.add_node("assess", steps.assess)
    graph.add_node("analyst_check", steps.analyst_check)
    graph.add_node("open_case", steps.open_case)
    graph.add_edge(START, "gather_context")
    graph.add_edge("gather_context", "assess")
    graph.add_edge("assess", "analyst_check")
    graph.add_conditional_edges("analyst_check", route_decision, ["open_case", END])
    graph.add_edge("open_case", END)
    return graph.compile(checkpointer=checkpointer)
