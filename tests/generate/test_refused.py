"""Specs that are valid, but that no working agent can be built from."""

import json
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
        "transactions: {type: array}",
        "transactions: {type: string}",
        '"get_transactions" returns a "transactions" of another type than the state field',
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
    "documents": (
        SPEC,
        '    query: "How to',
        '    # query: "How to',
        'say under "documents" what to look for: query: Payments for {transactions.note}',
    ),
    "feature that the store does not have": (
        SPEC,
        "features: [amount_vs_usual,",
        "features: [mood,",
        'the context store has no feature "mood"',
    ),
    "feature without a way to look it up": (
        SPEC,
        "  keys: {customer_id: customer.id}\n",
        "",
        'say under "keys" where the state holds the "customer_id" that features are found by',
    ),
    "key that no feature needs": (
        SPEC,
        "customer_id: customer.id}",
        "customer_id: customer.id, device_id: alert_id}",
        'no feature is found by "device_id", which is under "keys"',
    ),
    "features that nobody defined": (
        "features.json",
        '"features": [',
        '"figures": [',
        "features.json is not a list of features",
    ),
    "state field that is already taken": (
        SPEC,
        "  case_ref: {type: string}",
        "  case_ref: {type: string}\n  context: {type: string}",
        'rename the state field "context": a case keeps there what it knew',
    ),
    "features that no model reads": (
        SPEC,
        "{id: assess, type: llm, prompt: prompts/assess.md, output: [risk], next: analyst_check}",
        "{id: assess, type: code, function: own.rate, output: [risk], next: analyst_check}",
        "only a model reads features, and no step asks one",
    ),
    "second agent": (
        SPEC,
        "{id: assess, type: llm, prompt: prompts/assess.md, output: [risk], next: analyst_check}",
        "{id: assess, type: agent, card: other, next: analyst_check}",
        "cards/other.json not found: save it with forge fetch-card",
    ),
    "another agent gives nothing that is kept": (
        SPEC,
        "  sanctions: {type: enum, values: [clear, possible, match]}\n",
        "",
        'no state field keeps a result that "sanctions-check" always gives',
    ),
    "a default would look like an answer": (
        SPEC,
        "sanctions: {type: enum, values: [clear, possible, match]}",
        "sanctions: {type: enum, values: [clear, possible, match], default: clear}",
        '"sanctions" is filled by "sanctions-check", so it cannot be required or have a default',
    ),
    "a field with the name of the list of missing agents": (
        SPEC,
        "  case_ref: {type: string}",
        "  case_ref: {type: string}\n  missing: {type: string}",
        'rename the state field "missing"',
    ),
    "an agent that asks itself": (
        SPEC,
        "name: fraud-triage",
        "name: sanctions-check",
        '"check_sanctions" asks the agent itself, which would never end',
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
    # Otherwise a changed field would be missed there first.
    edit(SPEC, ' Payments for: {transactions.note}. Sanctions check: {sanctions}"', '"')
    edit(file, old, new)

    with pytest.raises(GenerateError) as refused:
        generate(demo / "agent.yaml")

    assert message in str(refused.value)
    assert {path.name for path in demo.iterdir() if path.is_dir()} == {
        "cards",
        "prompts",
        "scenarios",
        "tools",
    }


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


def test_a_step_cannot_depend_on_another_agent(demo: Path) -> None:
    path = demo / BANK
    listed = json.loads(path.read_text())
    [tool] = [each for each in listed["tools"] if each["name"] == "open_case"]
    tool["inputSchema"]["properties"]["sanctions"] = {"type": "string"}
    tool["inputSchema"]["required"].append("sanctions")
    path.write_text(json.dumps(listed))

    with pytest.raises(GenerateError, match='needs "sanctions", which may not be set'):
        generate(demo / "agent.yaml")


def test_a_state_field_with_the_name_of_the_sources(demo: Path, edit: Edit) -> None:
    edit(
        "agent.yaml",
        "  case_ref: {type: string}",
        "  case_ref: {type: string}\n  citations: {type: array}",
    )
    edit("agent.yaml", "output: [risk]", "output: [risk, citations]")
    with pytest.raises(GenerateError, match='rename the state field "citations"'):
        generate(demo / "agent.yaml")
