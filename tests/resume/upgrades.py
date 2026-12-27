"""Each function builds release 2 of the hand-written agent with one change made to it."""

from collections.abc import Callable
from typing import Any, Literal, NotRequired, TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel

from examples.handwritten.fraud_agent import Bank, FraudState, Steps, build_graph, route_decision
from tests.resume.harness import Graph, Release

Step = Callable[[Any], Any]


def as_dict(step: Step) -> Any:
    """Let a step written for a dict run against a Pydantic state."""

    def run(state: Any) -> Any:
        return step(state.model_dump() if isinstance(state, BaseModel) else state)

    return run


def assemble(
    saver: PostgresSaver,
    bank: Bank,
    *,
    state: type[Any] = FraudState,
    gather: str = "gather_context",
    assess: str = "assess",
    approval: tuple[str, ...] = ("analyst_check",),
    final: str = "open_case",
    review: Step | None = None,
    open_case: Step | None = None,
    before_final: tuple[str, Step] | None = None,
) -> Graph:
    steps = Steps(bank)
    graph = StateGraph(state)
    after_approval = before_final[0] if before_final else final

    graph.add_node(gather, as_dict(steps.gather_context))
    graph.add_node(assess, as_dict(steps.assess))
    graph.add_node(final, as_dict(open_case or steps.open_case))
    graph.add_edge(START, gather)
    graph.add_edge(gather, assess)
    graph.add_edge(final, END)
    if before_final:
        graph.add_node(before_final[0], as_dict(before_final[1]))
        graph.add_edge(before_final[0], final)

    for name in approval:
        graph.add_node(name, as_dict(review or steps.analyst_check))
        graph.add_conditional_edges(
            name, as_dict(route_decision), {"open_case": after_approval, END: END}
        )
    graph.add_edge(assess, approval[0] if approval else final)
    return graph.compile(checkpointer=saver)


# Steps


def paused_step_renamed(bank: Bank, saver: PostgresSaver) -> Graph:
    return assemble(saver, bank, approval=("human_review",))


def paused_step_removed(bank: Bank, saver: PostgresSaver) -> Graph:
    return assemble(saver, bank, approval=())


def paused_step_under_both_names(bank: Bank, saver: PostgresSaver) -> Graph:
    return assemble(saver, bank, approval=("human_review", "analyst_check"))


def passed_step_renamed(bank: Bank, saver: PostgresSaver) -> Graph:
    return assemble(saver, bank, assess="score")


def later_step_renamed(bank: Bank, saver: PostgresSaver) -> Graph:
    return assemble(saver, bank, final="file_case")


def edge_rerouted(bank: Bank, saver: PostgresSaver) -> Graph:
    return assemble(saver, bank, before_final=("notify", lambda state: {}))


STEP_UPGRADES: dict[str, Release] = {
    "no change": build_graph,
    "paused step renamed": paused_step_renamed,
    "paused step removed": paused_step_removed,
    "paused step under both names": paused_step_under_both_names,
    "passed step renamed": passed_step_renamed,
    "later step renamed": later_step_renamed,
    "edge rerouted": edge_rerouted,
}

# State fields. Each change is made to a TypedDict and to a Pydantic state.


class DictWithoutTransactions(TypedDict, total=False):
    alert_id: str
    customer: dict[str, Any]
    risk: str
    decision: str
    case_ref: str


class DictWithoutRisk(TypedDict, total=False):
    alert_id: str
    customer: dict[str, Any]
    transactions: list[Any]
    decision: str
    case_ref: str


class DictRiskRenamed(DictWithoutRisk, total=False):
    risk_level: str


class DictRiskNarrowed(DictWithoutRisk, total=False):
    risk: Literal["low", "high"]


class DictOptionalAdded(FraudState, total=False):
    channel: NotRequired[str]


class DictRequiredAdded(FraudState):
    channel: str


class ModelWithoutRisk(BaseModel):
    alert_id: str
    customer: dict[str, Any] | None = None
    transactions: list[Any] | None = None
    decision: str | None = None
    case_ref: str | None = None


class ModelState(ModelWithoutRisk):
    risk: str | None = None


class ModelWithoutTransactions(BaseModel):
    alert_id: str
    customer: dict[str, Any] | None = None
    risk: str | None = None
    decision: str | None = None
    case_ref: str | None = None


class ModelRiskRenamed(ModelWithoutRisk):
    risk_level: str | None = None


class ModelRiskNarrowed(ModelWithoutRisk):
    risk: Literal["low", "high"] | None = None


class ModelOptionalAdded(ModelState):
    channel: str | None = None


class ModelRequiredAdded(ModelState):
    channel: str


def with_state(
    state: type[Any],
    open_case: Callable[[Bank], Step] | None = None,
    review: Step | None = None,
) -> Release:
    def build(bank: Bank, saver: PostgresSaver) -> Graph:
        return assemble(
            saver,
            bank,
            state=state,
            review=review,
            open_case=open_case(bank) if open_case else None,
        )

    return build


def review_without_risk(state: Any) -> Any:
    return {"decision": interrupt({"alert_id": state["alert_id"]})}


def review_risk_level(state: Any) -> Any:
    return {
        "decision": interrupt({"alert_id": state["alert_id"], "risk_level": state["risk_level"]})
    }


def reads_risk_level(bank: Bank) -> Step:
    return lambda state: {"case_ref": bank.open_case(state["alert_id"], state["risk_level"])}


def reads_channel_if_set(bank: Bank) -> Step:
    def step(state: Any) -> Any:
        state.get("channel")
        return {"case_ref": bank.open_case(state["alert_id"], state["risk"])}

    return step


def reads_channel(bank: Bank) -> Step:
    def step(state: Any) -> Any:
        state["channel"]
        return {"case_ref": bank.open_case(state["alert_id"], state["risk"])}

    return step


# Release 1 with a Pydantic state, for the cases that need one.
pydantic_release_1 = with_state(ModelState)

FIELD_UPGRADES: dict[tuple[str, str], Release] = {
    ("unread field removed", "TypedDict"): with_state(DictWithoutTransactions),
    ("unread field removed", "Pydantic"): with_state(ModelWithoutTransactions),
    ("field removed, later step reads it", "TypedDict"): with_state(
        DictWithoutRisk, review=review_without_risk
    ),
    ("field removed, later step reads it", "Pydantic"): with_state(
        ModelWithoutRisk, review=review_without_risk
    ),
    ("field renamed", "TypedDict"): with_state(
        DictRiskRenamed, reads_risk_level, review_risk_level
    ),
    ("field renamed", "Pydantic"): with_state(
        ModelRiskRenamed, reads_risk_level, review_risk_level
    ),
    ("field type narrowed", "TypedDict"): with_state(DictRiskNarrowed),
    ("field type narrowed", "Pydantic"): with_state(ModelRiskNarrowed),
    ("optional field added", "TypedDict"): with_state(DictOptionalAdded, reads_channel_if_set),
    ("optional field added", "Pydantic"): with_state(ModelOptionalAdded, reads_channel_if_set),
    ("required field added, a step reads it", "TypedDict"): with_state(
        DictRequiredAdded, reads_channel
    ),
    ("required field added, a step reads it", "Pydantic"): with_state(
        ModelRequiredAdded, reads_channel
    ),
    ("required field added, nothing reads it", "TypedDict"): with_state(DictRequiredAdded),
    ("required field added, nothing reads it", "Pydantic"): with_state(ModelRequiredAdded),
}
