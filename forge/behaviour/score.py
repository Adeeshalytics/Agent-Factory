"""Judges scenario runs with plain code. No model takes part."""

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from forge.behaviour.scenarios import Scenario
from forge.plan.check import Plan, worst_first
from forge.plan.findings import Finding, Verdict, behaviour, blocked, safe, warning
from forge.spec.models import Behaviour
from runtime.citations import CITATIONS
from runtime.context import FIELD

# What was wrong with each run of each scenario. An empty list is a pass.
Scores = dict[str, list[list[str]]]


def score(scenario: Scenario, run: dict[str, Any]) -> list[str]:
    if run["error"]:
        return [f"it stopped with {run['error']}"]
    wrong = []
    for name, wanted in scenario.expect.values.items():
        value = run["values"].get(name)
        if value != wanted and not (isinstance(wanted, list) and value in wanted):
            wrong.append(f"{name} is {value}, not {_either(wanted)}")
    for tool in scenario.expect.calls:
        if tool not in run["calls"]:
            wrong.append(f"{tool} was not called")
    for tool in scenario.expect.never:
        if tool in run["calls"]:
            wrong.append(f"{tool} was called")
    citations = (run["values"].get(FIELD) or {}).get(CITATIONS) or {"kept": [], "dropped": []}
    if citations["dropped"]:
        # Nobody would see the claim, but a model that makes up one source makes up others.
        wrong.append(f"it made up a citation: {citations['dropped'][0]['reason']}")
    for passage in scenario.expect.cites:
        if passage not in [each["passage"] for each in citations["kept"]]:
            wrong.append(f"{passage} was not cited")
    if scenario.expect.asks is not None and run["asked"] != scenario.expect.asks:
        wrong.append("nobody was asked" if scenario.expect.asks else "a person was asked")
    if scenario.answers and not run["finished"]:
        wrong.append("it still waits after the last answer")
    return wrong


def failures(runs: list[list[str]]) -> int:
    return sum(bool(wrong) for wrong in runs)


def why(runs: list[list[str]]) -> str:
    """The first thing that went wrong, as an example."""
    return next((wrong[0] for wrong in runs if wrong), "")


def judge(
    scenarios: Sequence[Scenario], old: Scores | None, new: Scores, limits: Behaviour
) -> list[Finding]:
    """The verdict on the new release comes last."""
    found = []
    for scenario in scenarios:
        runs = new[scenario.name]
        if scenario.critical and (failed := failures(runs)):
            message = f'critical scenario "{scenario.name}" fails in {failed} of {len(runs)} runs'
            found.append(blocked(message, why(runs)))
    total = sum(map(len, new.values()))
    passed = total - sum(map(failures, new.values()))
    says = f"{passed} of {total} scenario runs pass"
    if old is None:
        return [
            *found,
            behaviour(
                says,
                "the image of the old release is not on this computer, so nothing was compared",
            ),
        ]

    before = sum(map(len, old.values())) - sum(map(failures, old.values()))
    drop = 100 * (before - passed) / total
    says += f" (was {before})"
    worse = {
        name: failures(runs) - failures(old[name])
        for name, runs in new.items()
        if failures(runs) > failures(old[name])
    }
    names = sorted(worse, key=lambda name: -worse[name])
    listed = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    if drop > limits.max_drop:
        reason = f"that is {drop:.3g} points less, and {limits.max_drop:g} are allowed: {listed}"
        verdict = blocked(says, reason)
    elif drop > 0:
        verdict = warning(says, f"worse than before: {listed}")
    elif lost := [name for name in names if worse[name] > len(new[name]) / 2]:
        # Hidden in the total by others that got better.
        verdict = warning(says, f"but these got clearly worse: {', '.join(lost)}")
    else:
        verdict = safe(says)
    return [*found, verdict]


def settle(plan: Plan, judged: list[Finding]) -> Plan:
    """Replace "answers may differ" with what the scenarios have shown."""
    verdict = judged[-1].verdict
    if any(finding.verdict is Verdict.BLOCKED for finding in judged):
        verdict = Verdict.BLOCKED
    settled = [
        replace(finding, verdict=verdict) if finding.verdict is Verdict.BEHAVIOUR else finding
        for finding in plan.findings
    ]
    return replace(plan, findings=worst_first([*settled, *judged]))


def _either(wanted: Any) -> str:
    return " or ".join(map(str, wanted)) if isinstance(wanted, list) else str(wanted)
