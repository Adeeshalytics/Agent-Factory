from pathlib import Path

import pytest
import yaml

from forge.spec.load import load_spec
from forge.spec.normal import NormalSpec
from tests.spec.conftest import FULL, Edit

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("path", [FULL / "agent.yaml", ROOT / "agents/fraud-triage/agent.yaml"])
def test_example_specs_are_valid(path: Path) -> None:
    spec = load_spec(path)

    assert spec.name == "fraud-triage"
    assert spec.start == "gather_context"


def test_hash_is_stable_between_releases_of_this_tool() -> None:
    # If this fails, every existing release.lock would look changed. Do it only on purpose.
    assert load_spec(FULL / "agent.yaml").hash == (
        "sha256:f671e141acbb4d79a4d2e9dfaa4f92fca4742eca315b61d5111d158abb848290"
    )


def test_reordering_and_formatting_leave_the_hash_unchanged(tmp_path: Path, edit: Edit) -> None:
    original = edit()
    before = load_spec(original).hash
    data = yaml.safe_load(original.read_text(encoding="utf-8"))

    data["tools"].reverse()
    data["steps"] = [data["steps"][0], *reversed(data["steps"][1:])]
    data["context"]["features"].reverse()
    data["guardrails"]["redact"].reverse()
    data["state"]["risk"]["values"].reverse()

    def reverse_keys(value: object) -> object:
        if isinstance(value, dict):
            return {key: reverse_keys(value[key]) for key in reversed(value)}
        return [reverse_keys(item) for item in value] if isinstance(value, list) else value

    text = yaml.safe_dump(reverse_keys(data), sort_keys=False, default_flow_style=False)
    assert text.index("api:") < text.index("apiVersion:")
    original.write_text("# a comment\n\n" + text, encoding="utf-8")

    assert load_spec(original).hash == before


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("  temperature: 0\n", ""),
        ("temperature: 0", "temperature: 0.0"),
        ("api:\n  scopes: {start: cases.write, approve: cases.approve}\n", "api:\n"),
        ("{type: object}", "{type: object, required: false}"),
        ("prompts/assess.md", "./prompts/assess.md"),
    ],
)
def test_same_meaning_gives_the_same_hash(old: str, new: str, edit: Edit) -> None:
    before = load_spec(edit()).hash

    assert load_spec(edit((old, new))).hash == before


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("version: 2.0.0", "version: 2.0.1"),
        ("temperature: 0", "temperature: 0.5"),
        ("[low, medium, high]", "[low, high]"),
        ("use: [get_customer, get_transactions]", "use: [get_transactions, get_customer]"),
        ("max_steps: 20", "max_steps: 21"),
        ("\nmoves:\n  - {from: analyst_check, to: human_review}\n", "\n"),
    ],
)
def test_real_changes_change_the_hash(old: str, new: str, edit: Edit) -> None:
    before = load_spec(edit()).hash

    assert load_spec(edit((old, new))).hash != before


def test_changing_the_first_step_changes_the_hash(edit: Edit) -> None:
    # Two steps in a loop, so either can come first and the spec stays valid.
    a = "  - {id: a, type: code, function: x.a, next: ask}\n"
    b = "  - {id: b, type: code, function: x.b, next: ask}\n"
    ask = "  - {id: ask, type: approval, output: [go], routes: {to_a: a, to_b: b, stop: end}}\n"
    head = (
        "apiVersion: agent/v1\nname: t\nversion: 1.0.0\nmodel: {provider: fake, name: f}\n"
        "state: {go: {type: enum, values: [to_a, to_b, stop]}}\nsteps:\n"
    )
    path = edit()
    path.write_text(head + a + b + ask, encoding="utf-8")
    first = load_spec(path)
    path.write_text(head + b + a + ask, encoding="utf-8")
    second = load_spec(path)

    assert (first.start, second.start) == ("a", "b")
    assert first.hash != second.hash


def test_prompt_text_changes_the_hash_but_line_endings_do_not(edit: Edit) -> None:
    path = edit()
    prompt = path.parent / "prompts/assess.md"
    text = prompt.read_bytes()
    before = load_spec(path).hash

    prompt.write_bytes(text.replace(b"\n", b"\r\n"))
    assert load_spec(path).hash == before

    prompt.write_bytes(text + b"Be strict.\n")
    assert load_spec(path).hash != before


def test_survives_a_round_trip_through_json() -> None:
    spec = load_spec(FULL / "agent.yaml")

    again = NormalSpec.model_validate_json(spec.to_json())

    assert again == spec
    assert again.hash == spec.hash
