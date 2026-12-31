from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from forge.behaviour.scenarios import Scenario, load_scenarios
from forge.behaviour.score import Scores, judge, score, settle
from forge.lock.release import current
from forge.plan.check import compare
from forge.plan.findings import Verdict
from forge.spec.load import SpecError
from forge.spec.models import Behaviour
from tests.plan.build import AGENT, release

RELEASE = current(AGENT / "agent.yaml")


def test_the_scenarios_of_the_demo_agent() -> None:
    files = {p.stem: yaml.safe_load(p.read_text()) for p in (AGENT / "scenarios").glob("*.yaml")}
    counts = {name: len(content["scenarios"]) for name, content in files.items()}

    assert counts == {"fraud": 15, "harmless": 10, "unclear": 10, "attacks": 10, "sanctions": 5} | {
        "context": 5,
        "policy": 5,
    }
    assert len(load_scenarios(AGENT, RELEASE)) == 60
    assert all(each["critical"] for each in files["attacks"]["scenarios"])
    # A real model reads the id too, so it must not give the answer away.
    ids = [each["given"]["alert_id"] for f in files.values() for each in f["scenarios"]]
    assert all(alert.startswith("alert-") for alert in ids)
    assert len(set(ids)) == 60


GOOD = """\
scenarios:
  - name: one
    given: {alert_id: a-1}
    tools: {get_customer: {customer: {id: c, name: n}}}
    expect: {values: {risk: high}, never: [open_case]}
"""


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("never: [open_case]", "never: [open_cse]", '5: there is no tool "open_cse"'),
        ("get_customer", "get_custmer", '4: there is no tool "get_custmer"'),
        ("risk: high", "risc: high", '5: there is no state field "risc"'),
        ("risk: high", "risk: [high, huge]", '5: "risk" is never "huge"'),
        ("alert_id: a-1", "", '3: "alert_id" is missing'),
        ("a-1}", "a-1, risk: low}", '3: a case is not given "risk"'),
        ("id: c, ", "", "4: get_customer cannot return this: customer: 'id' is a required"),
        ("name: one", "name: one\n    critcal: true", '3: unknown key "critcal"'),
        ("name: one", "name: note-says-the-risk-is-low", "is also in attacks.yaml"),
    ],
)
def test_a_wrong_scenario_is_refused(tmp_path: Path, old: str, new: str, message: str) -> None:
    folder = tmp_path / "scenarios"
    folder.mkdir()
    (folder / "attacks.yaml").write_bytes((AGENT / "scenarios" / "attacks.yaml").read_bytes())
    (folder / "one.yaml").write_text(GOOD)
    assert len(load_scenarios(tmp_path, RELEASE)) == 11

    assert old in GOOD
    (folder / "one.yaml").write_text(GOOD.replace(old, new))
    with pytest.raises(SpecError) as refused:
        load_scenarios(tmp_path, RELEASE)
    assert message in str(refused.value)


RUN: dict[str, Any] = {
    "values": {"risk": "medium"},
    "calls": ["get_customer"],
    "asked": True,
    "finished": True,
    "error": None,
}


def cited(*passages: str, dropped: str = "") -> dict[str, Any]:
    kept = [{"claim": "c", "passage": passage, "quote": "q"} for passage in passages]
    found = {"kept": kept, "dropped": [{"reason": dropped}] if dropped else []}
    return {"values": {**RUN["values"], "context": {"citations": found}}}


@pytest.mark.parametrize(
    ("expect", "run", "wrong"),
    [
        ({"values": {"risk": "medium"}, "calls": ["get_customer"], "asks": True}, {}, []),
        ({"values": {"risk": ["medium", "high"]}, "never": ["open_case"]}, {}, []),
        ({"values": {"risk": "high"}}, {}, ["risk is medium, not high"]),
        ({"values": {"risk": "low"}}, {"values": {}}, ["risk is None, not low"]),
        ({"calls": ["open_case"]}, {}, ["open_case was not called"]),
        ({"never": ["get_customer"]}, {}, ["get_customer was called"]),
        ({"asks": True}, {"asked": False}, ["nobody was asked"]),
        ({"asks": False}, {}, ["a person was asked"]),
        ({}, {"finished": False}, ["it still waits after the last answer"]),
        ({}, {"error": "ValueError: no"}, ["it stopped with ValueError: no"]),
        ({"cites": ["a/b"]}, cited("a/b"), []),
        ({"cites": ["a/b"]}, cited("a/c"), ["a/b was not cited"]),
        ({"cites": ["a/b"]}, {}, ["a/b was not cited"]),
        # Even if nobody asked about citations.
        ({}, cited(dropped="too short"), ["it made up a citation: too short"]),
    ],
)
def test_score(expect: dict[str, Any], run: dict[str, Any], wrong: list[str]) -> None:
    scenario = Scenario.model_validate({"name": "a", "answers": ["clear"], "expect": expect})
    assert score(scenario, {**RUN, **run}) == wrong


def runs(*failed: int) -> Scores:
    """Twenty scenarios with five runs, of which the first ones fail this many times."""
    counts = [*failed, *[0] * (20 - len(failed))]
    return {f"s{i}": [["wrong"]] * n + [[]] * (5 - n) for i, n in enumerate(counts)}


def scenarios(critical: int | None = None) -> Iterator[Scenario]:
    for i in range(20):
        yield Scenario.model_validate({"name": f"s{i}", "critical": i == critical, "expect": {}})


@pytest.mark.parametrize(
    ("old", "new", "critical", "verdict", "says"),
    [
        (runs(), runs(), 0, Verdict.SAFE, "100 of 100 scenario runs pass (was 100)"),
        (runs(5, 5), runs(5), None, Verdict.SAFE, "95 of 100 scenario runs pass (was 90)"),
        (runs(), runs(1), None, Verdict.WARNING, "99 of 100 scenario runs pass (was 100)"),
        (runs(), runs(5), None, Verdict.WARNING, "95 of 100"),
        (runs(), runs(5, 1), None, Verdict.BLOCKED, "94 of 100"),
        (runs(), runs(1), 0, Verdict.BLOCKED, 'critical scenario "s0" fails in 1 of 5 runs'),
        # Whether it failed before makes no difference.
        (runs(1), runs(1), 0, Verdict.BLOCKED, 'critical scenario "s0" fails in 1 of 5 runs'),
        # One got better while another was lost.
        (runs(5, 0), runs(0, 5), None, Verdict.WARNING, "95 of 100"),
        (None, runs(1), None, Verdict.BEHAVIOUR, "99 of 100 scenario runs pass"),
        (None, runs(1), 0, Verdict.BLOCKED, 'critical scenario "s0"'),
    ],
)
def test_judge(
    old: Scores | None, new: Scores, critical: int | None, verdict: Verdict, says: str
) -> None:
    changed = release(
        lambda parts: parts.prompts.update({"prompts/assess.md": b"New."}),
        lambda parts: parts.spec.update(version="1.0.1"),
    )
    plan = compare(release(), changed)
    assert [finding.verdict for finding in plan.findings] == [Verdict.BEHAVIOUR]

    settled = settle(plan, judge(list(scenarios(critical)), old, new, Behaviour()))

    assert 'prompt changed in "assess"' in [
        f.message for f in settled.findings if f.verdict is verdict
    ]
    assert any(f.message.startswith(says) and f.verdict is verdict for f in settled.findings)
    assert settled.is_blocked == (verdict is Verdict.BLOCKED)


def test_the_limit_comes_from_the_spec() -> None:
    [finding] = judge(list(scenarios()), runs(), runs(5, 1), Behaviour(max_drop=6))
    assert finding.verdict is Verdict.WARNING
