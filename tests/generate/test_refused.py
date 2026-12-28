"""Specs that are valid, but that no working agent can be built from."""

from pathlib import Path

import pytest

from forge.generate.build import GenerateError, generate
from tests.generate.conftest import Edit

SPEC, BANK = "agent.yaml", "tools/bank.json"

REFUSED = {
    "tool needs an input the case does not have": (
        SPEC,
        "alert_id: {type: string, required: true}",
        "alert: {type: string, required: true}",
        '"get_customer" needs "alert_id", and there is no state field with that name',
    ),
    "input may not be set yet": (
        SPEC,
        "alert_id: {type: string, required: true}",
        "alert_id: {type: string}",
        '"get_customer" needs "alert_id", which may not be set when "gather_context" runs',
    ),
    "a tool may clear what the next one needs": (
        BANK,
        '"customer": {\n            "$ref"',
        '"alert_id": {"type": "string"},\n          "customer": {\n            "$ref"',
        '"get_transactions" needs "alert_id", which may not be set when "gather_context" runs',
    ),
    "input has the wrong type": (
        SPEC,
        "alert_id: {type: string, required: true}",
        "alert_id: {type: integer, required: true}",
        '"get_customer" does not accept every value "alert_id" can have',
    ),
    "state allows a value the tool refuses": (
        SPEC,
        "values: [low, medium, high]",
        "values: [low, medium, high, extreme]",
        '"open_case" does not accept every value "risk" can have',
    ),
    "output has the wrong type": (
        SPEC,
        "customer: {type: object}",
        "customer: {type: string}",
        '"get_customer" returns a "customer" of another type than the state field',
    ),
    "write tool called a read": (
        SPEC,
        "access: write, approval: analyst_check",
        "access: read",
        '"open_case" takes an "idempotency_key", which only a write needs',
    ),
    "unknown tool": (
        BANK,
        '"name": "open_case"',
        '"name": "file_case"',
        'the server "bank" has no tool "open_case"',
    ),
    "write tool that cannot be retried safely": (
        BANK,
        '"idempotency_key": {',
        '"key": {',
        'write tool "open_case" takes no "idempotency_key"',
    ),
    "declared rename": (
        SPEC,
        "guardrails:",
        "moves: [{from: old_check, to: analyst_check}]\nguardrails:",
        '"moves" cannot be generated yet',
    ),
    "context": (
        SPEC,
        "guardrails:",
        "context: {features: [new_device]}\nguardrails:",
        '"context" cannot be generated yet',
    ),
    "second agent": (
        SPEC,
        "{id: assess, type: llm, prompt: prompts/assess.md, output: [risk], next: analyst_check}",
        "{id: assess, type: agent, card: other, next: analyst_check}",
        'steps of type "agent" cannot be generated yet',
    ),
    "provider without an adapter": (
        SPEC,
        "provider: fake",
        "provider: h2ogpte",
        'the provider "h2ogpte" cannot be generated yet',
    ),
    "package name that hides a library": (
        SPEC,
        "name: fraud-triage",
        "name: langgraph",
        'the name "langgraph" would hide a Python package',
    ),
}


@pytest.mark.parametrize("case", REFUSED)
def test_refused(case: str, demo: Path, edit: Edit) -> None:
    file, old, new, message = REFUSED[case]
    edit(file, old, new)

    with pytest.raises(GenerateError) as refused:
        generate(demo / "agent.yaml")

    assert message in str(refused.value)
    assert {path.name for path in demo.iterdir() if path.is_dir()} == {"prompts", "tools"}


def test_the_analyst_is_warned_of_values_that_can_change_after_the_decision(
    demo: Path, edit: Edit
) -> None:
    edit(SPEC, "routes: {escalate: open_case, clear: end}", "routes: {escalate: again, clear: end}")
    edit(
        SPEC,
        "  - {id: open_case, type",
        "  - {id: again, type: code, function: rules.again, output: [risk], next: open_case}\n"
        "  - {id: open_case, type",
    )

    notes = generate(demo / "agent.yaml").notes

    assert any('"again" can change "risk" after "analyst_check"' in note for note in notes)
