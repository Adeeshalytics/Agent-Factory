"""Every broken spec is refused with the right line and a message that says what to fix."""

from pathlib import Path

import pytest

from forge.spec.load import SpecError, load_spec
from tests.spec.conftest import Edit

ASSESS = (
    "  - {id: assess, type: llm, prompt: prompts/assess.md, output: [risk], next: human_review}"
)
OPEN_CASE = "  - {id: open_case, type: tools, use: [open_case], next: end}"
ROUTES = "routes: {escalate: open_case, clear: end}"

# name: (text to replace, replacement, text on the reported line, message)
BROKEN: dict[str, tuple[str, str, str, str]] = {
    "syntax error": ("scopes: {start", "scopes: {{start", "rate_limit", "starts on line 44"),
    "duplicate key": ("version: 2.0.0", "version: 2.0.0\nversion: 3.0.0", "3.0.0", "twice"),
    "anchor": ("state:", "state: &shared", "&shared", "anchors"),
    "missing key": ("name: fraud-triage\n", "", "apiVersion", 'missing "name"'),
    "misspelled key": ("prompt: prompts", "promt: prompts", "promt", 'unknown key "promt"'),
    "unknown step type": ("type: llm", "type: magic", "magic", "llm"),
    "version is a number": ("version: 2.0.0", "version: 2.0", "version", "quotes"),
    "version is not semantic": ("version: 2.0.0", "version: v2", "v2", "1.2.3"),
    "yes and no as answers": (
        ROUTES,
        "routes: {yes: open_case, no: end}",
        "yes:",
        "quotes",
    ),
    "yes and no as values": ("[clear, escalate]", "[no, yes]", "decision:", "quotes"),
    "enum without values": (
        "{type: enum, values: [low, medium, high]}",
        "{type: enum}",
        "risk:",
        "values",
    ),
    "default outside enum": (
        "values: [low, medium, high]}",
        "values: [low, medium, high], default: huge}",
        "risk:",
        "default",
    ),
    "python keyword as step": (
        "moves:\n  - {from: analyst_check",
        "moves:\n  - {from: class",
        "class",
        "Python",
    ),
    "duplicate step": (
        OPEN_CASE,
        f"{OPEN_CASE}\n{OPEN_CASE}",
        "id: open_case",
        'step "open_case" is defined twice',
    ),
    "unknown tool": (
        "use: [get_customer, get_transactions]",
        "use: [get_custmer, get_transactions]",
        "get_custmer",
        'did you mean "get_customer"',
    ),
    "unknown next step": (
        "next: check_sanctions",
        "next: check_sanction",
        "next: check_sanction",
        'did you mean "check_sanctions"',
    ),
    "unknown output field": ("output: [risk]", "output: [rsk]", "rsk", 'did you mean "risk"'),
    "key from a field that does not exist": (
        "new_device]",
        "new_device]\n  keys: {customer_id: custmer.id}",
        "customer_id: custmer.id",
        'did you mean "customer"',
    ),
    "key from inside a text": (
        "new_device]",
        "new_device]\n  keys: {customer_id: alert_id.id}",
        "customer_id: alert_id.id",
        '"alert_id" has to be an object',
    ),
    "key that is not a text": (
        "new_device]",
        "new_device]\n  keys: {customer_id: customer}",
        "customer_id: customer",
        '"customer" has to be a string',
    ),
    "search for a field that does not exist": (
        "top_k: 5",
        'top_k: 5, query: "{alert_ids}"',
        "alert_ids",
        'did you mean "alert_id"',
    ),
    "search for something inside a text": (
        "top_k: 5",
        'top_k: 5, query: "{alert_id.name}"',
        "alert_id.name",
        '"alert_id" has to be an object or a list',
    ),
    "search with a bracket too many": (
        "top_k: 5",
        'top_k: 5, query: "{alert_id"',
        'query: "{alert_id"',
        'a "{" or "}" is left over',
    ),
    "routes miss an answer": (
        ROUTES,
        "routes: {escalate: open_case}",
        "routes",
        '"clear"',
    ),
    "routes have an extra answer": (
        ROUTES,
        "routes: {escalate: open_case, clear: end, later: end}",
        "later",
        '"later"',
    ),
    "approval sets a field that is not an enum": (
        "output: [decision]",
        "output: [alert_id]",
        "output: [alert_id]",
        "enum",
    ),
    "unreachable step": (
        OPEN_CASE,
        f"{OPEN_CASE}\n  - {{id: orphan, type: agent, card: other, next: end}}",
        "orphan",
        "never reached",
    ),
    "endless loop": (
        ROUTES,
        "routes: {escalate: open_case, clear: open_case}",
        "",
        "",
    ),
    "write without approval": (
        "access: write, approval: human_review}",
        "access: write}",
        "access: write",
        "approval",
    ),
    "approval names a step that is not an approval": (
        "approval: human_review",
        "approval: assess",
        "approval: assess",
        "not an approval step",
    ),
    "approval on a read tool": (
        "{name: get_customer, server: bank, access: read}",
        "{name: get_customer, server: bank, access: read, approval: human_review}",
        "name: get_customer",
        "write",
    ),
    "path around the approval": (
        "use: [get_customer, get_transactions]",
        "use: [get_customer, open_case]",
        "id: gather_context",
        'without passing "human_review"',
    ),
    "analyst cannot refuse": (
        ROUTES,
        "routes: {escalate: open_case, clear: open_case}",
        "id: human_review",
        "refuse",
    ),
    "write repeats without a new approval": (
        OPEN_CASE,
        "  - {id: open_case, type: tools, use: [open_case], next: again}\n"
        "  - {id: again, type: tools, use: [open_case], next: end}",
        "id: again",
        "again",
    ),
    "moved name still in use": ("from: analyst_check", "from: assess", "assess, to", "still"),
    "moved to nowhere": ("to: human_review", "to: human_reviews", "human_reviews", "did you mean"),
    "prompt file missing": ("prompts/assess.md", "prompts/other.md", "other.md", "not found"),
    "prompt outside the folder": ("prompts/assess.md", "../assess.md", "../assess", "inside"),
    "prompt in the wrong case": ("prompts/assess.md", "prompts/ASSESS.md", "ASSESS", "prompt"),
    "prompt with a null character": ("prompts/assess.md", '"a\\0b"', '"a\\0b"', "not found"),
    "prompt with a backslash": ("prompts/assess.md", "prompts\\assess.md", "\\assess", "use /"),
    "custom tag": ("features: [", "features: !set [", "!set", "tags"),
    "merge key": ("moves:", "<<: {a: 1}\nmoves:", "<<", '"<<"'),
    "list as key": ("moves:", "? [a, b]\n: 1\nmoves:", "? [a, b]", "keys must be text"),
    "impossible date": ("cases.write", "2026-13-45", "2026-13-45", "month"),
    "date instead of text": ("cases.write", "2026-01-01", "2026-01-01", "quotes"),
    "number as enum value": ("[low, medium, high]", "[low, 2]", "risk:", 'item 2 of "values"'),
    "empty state field": ("customer: {type: object}", "customer:", "customer:", "keys and values"),
    "step written as text": (
        "  - {id: check_sanctions, type: agent, card: sanctions-check, next: assess}",
        "  - check_sanctions",
        "- check_sanctions",
        'item 2 of "steps" must be a group of keys and values',
    ),
    "bad rate limit": ("60/minute", "60 per minute", "60 per", "60/minute"),
    "fewer steps than any case needs": (
        "max_steps: 20",
        "max_steps: 3",
        "max_steps",
        "no case can finish: the shortest way takes",
    ),
    "zero step limit": ("max_steps: 20", "max_steps: 0", "max_steps", "greater than"),
}
# A loop needs two steps that only lead to each other.
BROKEN["endless loop"] = (
    OPEN_CASE,
    "  - {id: open_case, type: tools, use: [open_case], next: notify}\n"
    "  - {id: notify, type: agent, card: mailer, next: log_it}\n"
    "  - {id: log_it, type: agent, card: logger, next: notify}",
    "id: open_case",
    "never reach the end",
)


@pytest.mark.parametrize("name", BROKEN)
def test_broken_spec_is_refused(name: str, edit: Edit) -> None:
    old, new, line_text, message = BROKEN[name]
    path = edit((old, new))

    with pytest.raises(SpecError) as caught:
        load_spec(path)

    lines = path.read_text(encoding="utf-8").splitlines()
    reported = [(lines[p.line - 1], p.message) for p in caught.value.problems]
    assert any(line_text in line and message in text for line, text in reported), reported


def test_all_problems_are_reported_together(edit: Edit) -> None:
    path = edit(
        ("next: check_sanctions", "next: nowhere"),
        ("output: [risk]", "output: [nothing]"),
        ("to: human_review", "to: nobody"),
    )

    with pytest.raises(SpecError) as caught:
        load_spec(path)

    problems = caught.value.problems
    assert len(problems) == 3
    assert [p.line for p in problems] == sorted(p.line for p in problems)
    assert str(caught.value).startswith(f"{path}:{problems[0].line}: ")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "empty"),
        (b"- a\n- b\n", "mapping"),
        (b"a: 1\n---\nb: 2\n", "not valid YAML"),
        (b"name: \xff\xfe\n", "UTF-8"),
        (b"name: a\x00b\n", "not valid YAML"),
    ],
)
def test_file_that_is_not_a_spec(content: bytes, message: str, tmp_path: Path) -> None:
    path = tmp_path / "agent.yaml"
    path.write_bytes(content)

    with pytest.raises(SpecError, match=message):
        load_spec(path)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SpecError, match="not found"):
        load_spec(tmp_path / "agent.yaml")
