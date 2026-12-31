from itertools import permutations

import pytest
from fraud_triage.extensions.fake_model import ANSWERS
from fraud_triage.prompts import PROMPTS
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command

from examples.handwritten.fraud_agent import FakeBank, Transaction, score_risk
from tests.agents.releases import RELEASES
from tests.resume.harness import Outcome, Release, pause_case, resume_case


@pytest.fixture(params=RELEASES)
def build_graph(request: pytest.FixtureRequest) -> Release:
    return RELEASES[request.param]


def test_pauses_for_the_analyst_before_opening_a_case(
    build_graph: Release, saver: PostgresSaver, config: RunnableConfig
) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)

    result = graph.invoke({"alert_id": "alert-1"}, config)

    assert graph.get_state(config).next == ("analyst_check",)
    shown = result["__interrupt__"][0].value
    # The agent written by hand asks nobody about sanctions, and knows no features.
    shown.pop("context", None)
    assert (shown.pop("sanctions", "clear"), shown.pop("missing", [])) == ("clear", [])
    assert shown == {"alert_id": "alert-1", "risk": "medium"}
    assert bank.opened == []


def test_escalating_opens_one_case(
    build_graph: Release, saver: PostgresSaver, config: RunnableConfig
) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)
    graph.invoke({"alert_id": "alert-1"}, config)

    result = graph.invoke(Command(resume="escalate"), config)

    assert bank.opened == [{"alert_id": "alert-1", "risk": "medium"}]
    assert result["case_ref"] == "case-1"


def test_clearing_opens_nothing(
    build_graph: Release, saver: PostgresSaver, config: RunnableConfig
) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)
    graph.invoke({"alert_id": "alert-1"}, config)

    result = graph.invoke(Command(resume="clear"), config)

    assert bank.opened == []
    assert result["decision"] == "clear"
    assert graph.get_state(config).next == ()


def test_unknown_decision_is_rejected_and_can_be_corrected(
    build_graph: Release, saver: PostgresSaver, config: RunnableConfig
) -> None:
    bank = FakeBank()
    graph = build_graph(bank, saver)
    graph.invoke({"alert_id": "alert-1"}, config)

    with pytest.raises(ValueError, match="maybe"):
        graph.invoke(Command(resume="maybe"), config)

    assert bank.opened == []
    assert graph.get_state(config).next == ("analyst_check",)
    graph.invoke(Command(resume="escalate"), config)
    assert bank.opened == [{"alert_id": "alert-1", "risk": "medium"}]


@pytest.mark.parametrize(("old", "new"), list(permutations(RELEASES.values())))
def test_a_case_paused_on_one_agent_finishes_on_the_other(
    old: Release, new: Release, config: RunnableConfig
) -> None:
    pause_case(config, old)

    assert resume_case(config, new).outcome is Outcome.COMPLETED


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
    known = {"transactions": transactions, "sanctions": "clear"}
    assert ANSWERS["assess"](PROMPTS["assess"], known) == {"risk": expected}
