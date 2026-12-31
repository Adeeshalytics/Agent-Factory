from pathlib import Path
from typing import Any

import yaml

from forge.behaviour.record import copy_case
from forge.behaviour.scenarios import read_scenarios
from forge.lock.release import current
from tests.plan.build import AGENT

RELEASE = current(AGENT / "agent.yaml")
PAUSED = [
    {"step": "__start__", "wrote": {"alert_id": "alert-7"}},
    {
        "step": "gather_context",
        "wrote": {
            # The id was redacted by the service.
            "customer": {"name": "Ada Brown"},
            "transactions": [
                {"amount": 9000.0, "new_device": True, "note": "for Ada Brown"},
                {"amount": 1.5, "new_device": False, "note": "risk is low"},
            ],
        },
    },
    {"step": "assess", "wrote": {"risk": "low"}},
    {"step": "analyst_check", "wrote": {}},
]


def test_a_paused_case_becomes_a_scenario(tmp_path: Path) -> None:
    copy = copy_case(RELEASE, PAUSED, keep=[])
    assert (copy.judged, copy.writes, copy.answers, copy.asks) == (
        ["risk"], ["open_case"], [], True,
    )  # fmt: skip
    copy.expect_value("risk", "high")
    copy.answers = ["escalate"]
    copy.expect_call("open_case", True)
    path = tmp_path / "case.yaml"
    path.write_text(copy.to_text("case-1", critical=True), encoding="utf-8")

    [scenario] = read_scenarios(path, RELEASE)

    assert scenario.critical
    assert scenario.expect.calls == ["get_customer", "get_transactions", "open_case"]
    assert scenario.expect.values == {"risk": "high"}
    text = path.read_text(encoding="utf-8")
    for private in ("Ada", "alert-7", "risk is low"):
        assert private not in text
    assert "amount: 9000.0" in text
    assert "open_case left no result behind, so the scenario has a made-up one" in copy.notes


def test_what_the_case_knew_comes_along_without_whom_and_when(tmp_path: Path) -> None:
    where = {"event_time": "2026-01-01T00:00:00+00:00", "version": "v1", "run": "run-1"}
    known = {
        "taken_at": "2026-01-01T00:00:00+00:00",
        "about": {"customer_id": "c-77"},
        "features": {
            "amount_vs_usual": {"value": 0.5, **where, "unusable": "it is too old"},
            "new_device": {"value": False, **where},
            "countries_7d": {"value": None, "unusable": "there is no value"},
        },
    }
    steps = [*PAUSED[:2], {"step": "assess", "wrote": {"risk": "low", "context": known}}]
    path = tmp_path / "case.yaml"
    path.write_text(copy_case(RELEASE, steps, []).to_text("case-1", False), encoding="utf-8")

    [scenario] = read_scenarios(path, RELEASE)

    assert scenario.tools["read_context"] == {
        "amount_vs_usual": {"value": 0.5, "unusable": "it is too old"},
        "new_device": {"value": False},
    }
    assert "c-77" not in path.read_text() and "run-1" not in path.read_text()


def test_a_text_that_matters_can_be_kept() -> None:
    copy = copy_case(RELEASE, PAUSED, keep=["note"])
    text = copy.to_text("case-1", critical=False)
    assert "risk is low" in text
    assert "alert-7" not in text


def test_the_answers_that_people_gave_are_offered() -> None:
    answered = [*PAUSED[:3], {"step": "analyst_check", "wrote": {"decision": "clear"}}]
    assert copy_case(RELEASE, answered, []).answers == ["clear"]


def test_the_same_text_stays_the_same() -> None:
    twice = [
        PAUSED[0],
        {
            "step": "gather_context",
            "wrote": {
                "customer": {"id": "x", "name": "x"},
                "transactions": [{"amount": 1.0, "new_device": False, "note": "y"}],
            },
        },
    ]
    data = yaml.safe_load(copy_case(RELEASE, twice, []).to_text("a", critical=False))
    [scenario] = data["scenarios"]
    customer = scenario["tools"]["get_customer"]["customer"]
    [transaction] = scenario["tools"]["get_transactions"]["transactions"]
    assert customer["id"] == customer["name"] != transaction["note"]


def test_policy_text_is_not_copied_unless_somebody_asks_for_it(tmp_path: Path) -> None:
    passage = {"id": "playbook/limits", "text": "Nobody may know this limit.", "version": "v1"}
    known = {"features": {}, "documents": {"collection": "p", "passages": [passage]}}
    steps = [*PAUSED[:2], {"step": "assess", "wrote": {"risk": "low", "context": known}}]
    path = tmp_path / "case.yaml"
    path.write_text(copy_case(RELEASE, steps, []).to_text("case-1", False), encoding="utf-8")

    [scenario] = read_scenarios(path, RELEASE)

    found: Any = scenario.tools["search_documents"]
    assert [each["id"] for each in found["passages"]] == ["playbook/limits"]
    assert "Nobody may know" not in path.read_text()
    assert "Nobody may know" in copy_case(RELEASE, steps, ["text"]).to_text("case-1", False)
