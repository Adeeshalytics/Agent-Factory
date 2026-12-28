import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command

from examples.handwritten.fraud_agent import FakeBank, Transaction, build_graph, score_risk


def test_pauses_for_the_analyst_before_opening_a_case(
    saver: PostgresSaver, config: RunnableConfig
) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)

    result = graph.invoke({"alert_id": "alert-1"}, config)

    assert graph.get_state(config).next == ("analyst_check",)
    assert result["__interrupt__"][0].value == {"alert_id": "alert-1", "risk": "medium"}
    assert bank.opened == []


def test_escalating_opens_one_case(saver: PostgresSaver, config: RunnableConfig) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)
    graph.invoke({"alert_id": "alert-1"}, config)

    result = graph.invoke(Command(resume="escalate"), config)

    assert bank.opened == [{"alert_id": "alert-1", "risk": "medium"}]
    assert result["case_ref"] == "case-1"


def test_clearing_opens_nothing(saver: PostgresSaver, config: RunnableConfig) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)
    graph.invoke({"alert_id": "alert-1"}, config)

    result = graph.invoke(Command(resume="clear"), config)

    assert bank.opened == []
    assert result["decision"] == "clear"
    assert graph.get_state(config).next == ()


def test_unknown_decision_is_rejected(saver: PostgresSaver, config: RunnableConfig) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)
    graph.invoke({"alert_id": "alert-1"}, config)

    with pytest.raises(ValueError, match="maybe"):
        graph.invoke(Command(resume="maybe"), config)

    assert bank.opened == []


@pytest.mark.parametrize(
    ("transactions", "expected"),
    [
        ([], "low"),
        ([{"amount": 40.0, "new_device": False}], "low"),
        ([{"amount": 40.0, "new_device": True}], "medium"),
        ([{"amount": 5000.0, "new_device": False}], "medium"),
        ([{"amount": 5000.0, "new_device": True}], "high"),
    ],
)
def test_risk_scoring(transactions: list[Transaction], expected: str) -> None:
    assert score_risk(transactions) == expected
