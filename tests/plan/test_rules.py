"""One upgrade for every rule, with everything the plan says about it."""

from dataclasses import dataclass, field
from typing import Any

import pytest

from forge.plan.check import compare
from forge.plan.findings import Bump, Verdict
from tests.plan.build import Change, Parts, release

BLOCKED, BREAKING, WARNING, BEHAVIOUR, SAFE = Verdict
PATCH, MINOR, MAJOR = Bump


@dataclass
class Rule:
    change: Change
    says: list[tuple[Verdict, str]]
    needs: Bump
    paused: dict[str, int] | None = None
    before: Change = field(default=lambda parts: None)


def rename_approval(parts: Parts) -> None:
    parts.rename_step("analyst_check", "human_review")


def declare(old: str, new: str) -> Change:
    return lambda parts: parts.spec.setdefault("moves", []).append({"from": old, "to": new})


def rename_approval_with_move(parts: Parts) -> None:
    rename_approval(parts)
    declare("analyst_check", "human_review")(parts)


def approval_becomes_code(parts: Parts) -> None:
    parts.tool("open_case").update(approval="second_check")
    parts.spec["steps"].remove(parts.step("analyst_check"))
    parts.spec["steps"] += [
        {"id": "analyst_check", "type": "code", "function": "a.b", "next": "second_check"},
        {
            "id": "second_check",
            "type": "approval",
            "output": ["decision"],
            "routes": {"escalate": "open_case", "clear": "end"},
        },
    ]


def move_approval_to_code(parts: Parts) -> None:
    approval_becomes_code(parts)
    parts.spec = {**parts.spec, "steps": [dict(step) for step in parts.spec["steps"]]}
    parts.step("assess")["next"] = "prepare"
    parts.step("analyst_check")["id"] = "prepare"
    declare("analyst_check", "prepare")(parts)


def all_of(*changes: Change) -> Change:
    def change(parts: Parts) -> None:
        for each in changes:
            each(parts)

    return change


def needs_alert(parts: Parts) -> None:
    takes = parts.cards["sanctions-check"]["inputSchema"]
    takes["properties"]["alert_id"] = {"type": "string"}
    takes["required"].append("alert_id")


def may_say_more(*names: str) -> Change:
    def change(parts: Parts) -> None:
        parts.state["note"] = {"type": "string"}
        for name in names:
            gives = parts.cards["sanctions-check"]["outputSchema"]["properties"]
            gives[name] = {"type": "string"}

    return change


def new_step(parts: Parts) -> None:
    parts.add_step({"id": "tidy", "type": "code", "function": "rules.tidy"}, after="assess")


def tidy_up(parts: Parts) -> Parts:
    parts.add_step({"id": "tidy", "type": "code", "function": "rules.tidy"}, after="open_case")
    return parts


def second_approval(parts: Parts) -> Parts:
    parts.state["final"] = {"type": "enum", "values": ["yes", "no"]}
    routes = {"yes": "open_case", "no": "end"}
    step = {"id": "chief_check", "type": "approval", "output": ["final"], "routes": routes}
    parts.spec["steps"].append(step)
    parts.step("analyst_check")["routes"]["escalate"] = "chief_check"
    return parts


def sanctions_before_the_approval(parts: Parts) -> None:
    parts.state["sanctions"] = {"type": "string"}
    step = {"id": "screen", "type": "code", "function": "rules.screen", "output": ["sanctions"]}
    parts.add_step(step, after="assess")
    parts.takes("open_case")["properties"]["sanctions"] = {"type": "string"}


def narrow(name: str, schema: dict[str, Any]) -> Change:
    return lambda parts: parts.state.update({name: schema})


def customer_renamed(parts: Parts) -> None:
    parts.state["client"] = parts.state.pop("customer")
    result = parts.returns("get_customer")
    result["properties"] = {"client": result["properties"]["customer"]}
    result["required"] = ["client"]


def field_unknown_to_open_case(parts: Parts) -> None:
    parts.state["channel"] = {"type": "string"}
    parts.takes("open_case")["properties"]["channel"] = {"type": "string"}


def severity(parts: Parts) -> None:
    parts.state["severity"] = {"type": "string", "default": "normal"}
    parts.takes("open_case")["properties"]["severity"] = {"type": "string"}


def severity_required(parts: Parts) -> None:
    severity(parts)
    parts.takes("open_case")["required"].append("severity")


def forget_case_ref(parts: Parts) -> None:
    parts.returns("open_case").update(properties={}, required=[])


def memo(parts: Parts) -> None:
    parts.state["memo"] = {"type": "string"}


def sends_memo(parts: Parts) -> None:
    memo(parts)
    parts.takes("open_case")["properties"]["memo"] = {"type": "string"}


def searches(collection: str, **more: str) -> Change:
    def change(parts: Parts) -> None:
        parts.spec["context"] = {"documents": {"collection": collection, **more}}

    return change


def features(keys: dict[str, str] | None = None, **hashes: str) -> Change:
    def change(parts: Parts) -> None:
        parts.spec["context"] = {"features": list(hashes), "keys": keys or {}}
        parts.features = hashes

    return change


def write_twice(*order: str) -> Change:
    def change(parts: Parts) -> None:
        parts.tools["tag_case"] = {**parts.tools["open_case"], "name": "tag_case"}
        parts.spec["tools"].append({**parts.tool("open_case"), "name": "tag_case"})
        parts.step("open_case")["use"] = list(order)

    return change


SCOPED = {"scopes": {"start": "fraud.start"}}
RENAMED = 'step "analyst_check" renamed to "human_review"'
ASSESS_RENAMED = 'step "assess" renamed to "score"'

RULES = {
    # Steps
    "approval renamed, nobody has counted": Rule(rename_approval, [(BREAKING, RENAMED)], MAJOR),
    "approval renamed, cases paused there": Rule(
        rename_approval, [(BREAKING, RENAMED)], MAJOR, {"analyst_check": 7}
    ),
    "approval renamed, none paused there": Rule(
        rename_approval, [(WARNING, RENAMED)], MAJOR, {"analyst_check": 0}
    ),
    "approval renamed under moves": Rule(
        rename_approval_with_move, [(SAFE, RENAMED)], PATCH, {"analyst_check": 7}
    ),
    "move to a step that asks nothing": Rule(
        move_approval_to_code,
        [
            (BREAKING, 'step "analyst_check" is moved to "prepare", which is not an approval'),
            (BEHAVIOUR, 'new step "prepare" (code)'),
            (BEHAVIOUR, '"assess" goes to "prepare", not "second_check"'),
        ],
        MAJOR,
    ),
    "move kept, cases still there": Rule(
        rename_approval_with_move, [], PATCH, {"analyst_check": 1}, rename_approval_with_move
    ),
    "move kept, no case left": Rule(
        rename_approval_with_move,
        [(SAFE, 'the move from "analyst_check" can be removed')],
        PATCH,
        {},
        rename_approval_with_move,
    ),
    "move dropped, cases still there": Rule(
        rename_approval,
        [(BREAKING, 'the move from "analyst_check" was dropped')],
        MAJOR,
        {"analyst_check": 1},
        rename_approval_with_move,
    ),
    "move dropped, no case left": Rule(
        rename_approval,
        [(SAFE, 'the move from "analyst_check" was dropped')],
        MAJOR,
        {"human_review": 4},
        rename_approval_with_move,
    ),
    "approval turned into code": Rule(
        approval_becomes_code,
        [
            (BREAKING, 'step "analyst_check" changed from approval to code'),
            (BEHAVIOUR, '"assess" goes to "analyst_check", not "second_check"'),
        ],
        MAJOR,
    ),
    "other step renamed": Rule(
        lambda parts: parts.rename_step("assess", "score"), [(WARNING, ASSESS_RENAMED)], PATCH
    ),
    "other step renamed, a failed case is there": Rule(
        lambda parts: parts.rename_step("assess", "score"),
        [(BREAKING, ASSESS_RENAMED)],
        MAJOR,
        {"assess": 1},
    ),
    "step removed": Rule(
        lambda parts: None,
        [(WARNING, 'step "tidy" removed'), (BEHAVIOUR, '"assess" goes to "analyst_check"')],
        PATCH,
        before=new_step,
    ),
    "step added": Rule(
        new_step,
        [(BEHAVIOUR, 'new step "tidy" (code)'), (BEHAVIOUR, '"assess" goes to "tidy"')],
        MINOR,
    ),
    "answer rerouted": Rule(
        lambda parts: (tidy_up(parts), parts.step("analyst_check")["routes"].update(clear="tidy")),
        [(BEHAVIOUR, '"analyst_check" goes to "tidy" after "clear", not "end"')],
        PATCH,
        before=tidy_up,
    ),
    "waiting cases lack a new field": Rule(
        sanctions_before_the_approval,
        [
            (BREAKING, '"analyst_check" needs "sanctions"'),
            (BREAKING, '"open_case" needs "sanctions"'),
            (BREAKING, 'whoever approves a case at "analyst_check" was not shown "sanctions"'),
            (BEHAVIOUR, 'new step "screen" (code)'),
            (BEHAVIOUR, '"assess" goes to "screen"'),
            (BEHAVIOUR, 'tool open_case: new optional field "sanctions", which is now sent'),
            (SAFE, 'state field "sanctions" added'),
        ],
        MAJOR,
    ),
    "write moved to another place in its step": Rule(
        write_twice("tag_case", "open_case"),
        [
            (WARNING, '"open_case" is now call 2 of "open_case"'),
            (WARNING, '"tag_case" is now call 1 of "open_case"'),
            (BEHAVIOUR, '"open_case" calls "tag_case", "open_case"'),
        ],
        PATCH,
        before=write_twice("open_case", "tag_case"),
    ),
    "write waits for another approval": Rule(
        lambda parts: (
            second_approval(parts),
            parts.tool("open_case").update(approval="chief_check"),
        ),
        [(WARNING, 'write tool open_case now waits for "chief_check", not "analyst_check"')],
        PATCH,
        before=second_approval,
    ),
    # State
    "field renamed": Rule(
        customer_renamed,
        [
            (BREAKING, 'state field "customer" renamed to "client"'),
            (BREAKING, 'tool get_customer: result "customer" removed'),
            (BEHAVIOUR, 'tool get_customer: result "client" is new and is now kept'),
        ],
        MAJOR,
    ),
    "enum value removed": Rule(
        narrow("risk", {"type": "enum", "values": ["low", "high"]}),
        [(BREAKING, 'state field "risk" no longer allows medium')],
        MAJOR,
    ),
    "type narrowed": Rule(
        narrow("note", {"type": "integer"}),
        [(BREAKING, 'state field "note" narrowed from number to integer')],
        MAJOR,
        before=narrow("note", {"type": "number"}),
    ),
    "type changed": Rule(
        narrow("note", {"type": "integer"}),
        [(BREAKING, 'state field "note" changed from string to integer')],
        MAJOR,
        before=narrow("note", {"type": "string"}),
    ),
    "type widened": Rule(
        narrow("note", {"type": "number"}),
        [(SAFE, 'state field "note" now allows more values')],
        MINOR,
        before=narrow("note", {"type": "integer"}),
    ),
    "field removed, a later step uses it": Rule(
        lambda parts: None,
        [
            (BREAKING, 'state field "channel" removed'),
            (WARNING, 'tool open_case: field "channel" removed'),
        ],
        MAJOR,
        before=field_unknown_to_open_case,
    ),
    "field removed, nobody uses it again": Rule(
        lambda parts: None,
        [(WARNING, 'state field "note" removed')],
        PATCH,
        before=narrow("note", {"type": "string"}),
    ),
    "field removed, used by a step a failed case has yet to run": Rule(
        lambda parts: None,
        [(BREAKING, 'state field "note" removed')],
        MAJOR,
        {"assess": 1},
        narrow("note", {"type": "string"}),
    ),
    "field that callers send removed": Rule(
        lambda parts: None,
        [(BREAKING, 'state field "channel" removed')],
        MAJOR,
        before=narrow("channel", {"type": "string", "required": True}),
    ),
    "field no longer taken from callers": Rule(
        narrow("channel", {"type": "string"}),
        [(BREAKING, 'state field "channel" is no longer required')],
        MAJOR,
        before=narrow("channel", {"type": "string", "required": True}),
    ),
    "optional field added": Rule(
        narrow("note", {"type": "string"}), [(SAFE, 'state field "note" added')], MINOR
    ),
    "required field added": Rule(
        narrow("note", {"type": "string", "required": True}),
        [(BREAKING, 'required state field "note" added without a default')],
        MAJOR,
    ),
    "required field added with a default": Rule(
        narrow("note", {"type": "string", "required": True, "default": ""}),
        [(SAFE, 'state field "note" added')],
        MINOR,
    ),
    "field made required": Rule(
        narrow("note", {"type": "string", "required": True}),
        [(BREAKING, 'state field "note" is now required and has no default')],
        MAJOR,
        before=narrow("note", {"type": "string"}),
    ),
    "default changed": Rule(
        narrow("note", {"type": "string", "default": "b"}),
        [(BEHAVIOUR, 'the default of state field "note" changed')],
        PATCH,
        before=narrow("note", {"type": "string", "default": "a"}),
    ),
    # Tools
    "tool gains a required input": Rule(
        severity_required,
        [
            (BREAKING, 'tool open_case: new required field "severity"'),
            (BREAKING, 'whoever approves a case at "analyst_check" was not shown "severity"'),
            (SAFE, 'state field "severity" added'),
        ],
        MAJOR,
    ),
    "tool gains an optional input": Rule(
        lambda parts: parts.takes("open_case")["properties"].update(memo={"type": "string"}),
        [(SAFE, 'tool open_case: new optional field "memo"')],
        MINOR,
    ),
    "write sends more than the approval of a paused case showed": Rule(
        sends_memo,
        [
            (BREAKING, 'whoever approves a case at "analyst_check" was not shown "memo"'),
            (BEHAVIOUR, 'tool open_case: new optional field "memo", which is now sent'),
        ],
        MAJOR,
        before=memo,
    ),
    "write sends more, but nobody waits": Rule(
        sends_memo,
        [(BEHAVIOUR, 'tool open_case: new optional field "memo", which is now sent')],
        MAJOR,
        before=memo,
        paused={},
    ),
    "write sends more, and one has failed after its approval": Rule(
        sends_memo,
        [
            (BREAKING, 'whoever approves a case at "analyst_check" was not shown "memo"'),
            (BEHAVIOUR, 'tool open_case: new optional field "memo", which is now sent'),
        ],
        MAJOR,
        before=memo,
        paused={"open_case": 1},
    ),
    "optional input made required": Rule(
        severity_required,
        [(BREAKING, 'tool open_case: field "severity" is now required')],
        MAJOR,
        before=severity,
    ),
    "tool accepts less": Rule(
        lambda parts: (
            parts.takes("open_case")["properties"]["risk"].update(enum=["low", "high"]),
            narrow("risk", {"type": "enum", "values": ["low", "high"]})(parts),
        ),
        [
            (BREAKING, 'state field "risk" no longer allows medium'),
            (BREAKING, 'tool open_case: field "risk" accepts less than before'),
        ],
        MAJOR,
    ),
    "tool loses an output": Rule(
        forget_case_ref,
        [
            (BREAKING, 'tool open_case: result "case_ref" removed'),
            (BREAKING, 'callers no longer get the result "case_ref"'),
        ],
        MAJOR,
    ),
    "output may be missing": Rule(
        lambda parts: parts.returns("open_case").update(required=[]),
        [(BREAKING, 'tool open_case: result "case_ref" may now be missing')],
        MAJOR,
    ),
    "limit the rules cannot read": Rule(
        lambda parts: parts.takes("open_case")["properties"]["alert_id"].update(pattern="^A"),
        [(WARNING, 'tool open_case: the limits on field "alert_id" changed')],
        PATCH,
    ),
    "limit deep inside a result": Rule(
        lambda parts: parts.returns("get_customer")["$defs"]["Customer"].update(required=["id"]),
        [(WARNING, 'tool get_customer: the limits on result "customer" changed')],
        PATCH,
    ),
    "tool changed in an unknown way": Rule(
        lambda parts: parts.tools["open_case"].update(annotations={"destructiveHint": True}),
        [(WARNING, "tool open_case changed in a way the rules do not know")],
        PATCH,
    ),
    "tool description changed": Rule(
        lambda parts: parts.tools["open_case"].update(description="Opens a case."),
        [(BEHAVIOUR, "the description of tool open_case changed")],
        PATCH,
    ),
    "tool on another server": Rule(
        lambda parts: parts.tool("open_case").update(server="bank-two"),
        [(WARNING, 'tool open_case moved from server "bank" to "bank-two"')],
        PATCH,
    ),
    # Other agents
    "asks another agent": Rule(
        Parts.ask_agent,
        [
            (BEHAVIOUR, 'new step "check_sanctions" (agent)'),
            (BEHAVIOUR, '"gather_context" goes to "check_sanctions", not "assess"'),
            (SAFE, 'state field "sanctions" added'),
        ],
        MINOR,
    ),
    "another agent needs more": Rule(
        all_of(Parts.ask_agent, needs_alert),
        [(BREAKING, 'agent sanctions-check: new required field "alert_id"')],
        MAJOR,
        before=Parts.ask_agent,
    ),
    "another agent says less": Rule(
        all_of(Parts.ask_agent, may_say_more()),
        [
            (BREAKING, 'agent sanctions-check: result "note" removed'),
            (BREAKING, 'callers no longer get the result "note"'),
        ],
        MAJOR,
        before=all_of(Parts.ask_agent, may_say_more("note")),
    ),
    "another agent describes itself in other words": Rule(
        all_of(
            Parts.ask_agent,
            lambda parts: parts.cards["sanctions-check"].update(description="Looks at names."),
        ),
        [(BEHAVIOUR, "the description of agent sanctions-check changed")],
        PATCH,
        before=Parts.ask_agent,
    ),
    # Settings
    "prompt changed": Rule(
        lambda parts: parts.prompts.update({"prompts/assess.md": b"Be strict."}),
        [(BEHAVIOUR, 'prompt changed in "assess"')],
        PATCH,
    ),
    "model changed": Rule(
        lambda parts: parts.spec.update(model={"provider": "ollama", "name": "m"}),
        [(BEHAVIOUR, "model changed from fake fixed-rules to ollama m")],
        PATCH,
    ),
    "API scope changed": Rule(
        lambda parts: parts.spec.update(api=SCOPED),
        [(BREAKING, "the API scope to start a case changed")],
        MAJOR,
    ),
    "API rate limit lowered": Rule(
        lambda parts: parts.spec.update(api={"rate_limit": "100/hour"}),
        [(WARNING, "the API rate limit fell from 60/minute to 100/hour")],
        PATCH,
    ),
    "limit lowered": Rule(
        lambda parts: parts.spec["guardrails"].update(max_steps=5),
        [(WARNING, "max_steps lowered from 20 to 5")],
        PATCH,
    ),
    "field no longer redacted": Rule(
        lambda parts: parts.spec["guardrails"].update(redact=["national_id"]),
        [(WARNING, '"account_number" is no longer redacted')],
        PATCH,
    ),
    "feature definition changed": Rule(
        features(spend="2"),
        [(WARNING, 'the definition of feature "spend" changed')],
        PATCH,
        before=features(spend="1"),
    ),
    "features looked up by something else": Rule(
        features(keys={"customer_id": "customer.id"}, spend="1"),
        [(BEHAVIOUR, "features are looked up by something else")],
        PATCH,
        before=features(keys={"customer_id": "customer.number"}, spend="1"),
    ),
    "documents added": Rule(
        searches("policy"),
        [(BEHAVIOUR, "the document search was added")],
        MINOR,
    ),
    "documents searched for something else": Rule(
        searches("policy", query="new"),
        [(BEHAVIOUR, "the document search was changed")],
        PATCH,
        before=searches("policy", query="old"),
    ),
    "documents removed": Rule(
        lambda parts: None,
        [(BEHAVIOUR, "the document search was removed")],
        PATCH,
        before=searches("policy"),
    ),
    "own code changed": Rule(
        lambda parts: parts.code.update({"extensions/rules.py": "e2"}),
        [(BEHAVIOUR, "your own code changed: extensions/rules.py")],
        PATCH,
    ),
    "LangGraph upgraded": Rule(
        lambda parts: parts.packages.update(langgraph="1.4.0"),
        [(WARNING, "langgraph changed from 1.3.6 to 1.4.0")],
        PATCH,
    ),
}


@pytest.mark.parametrize("name", RULES)
def test_rule(name: str) -> None:
    rule = RULES[name]

    plan = compare(release(rule.before), release(rule.change), rule.paused)

    said = [(finding.verdict, finding.message) for finding in plan.findings]
    assert len(said) == len(rule.says), said
    for expected, actual in zip(rule.says, said, strict=True):
        assert actual[0] is expected[0] and actual[1].startswith(expected[1]), said
    assert (plan.needed or PATCH) is rule.needs


def test_a_result_that_callers_always_got_may_now_be_missing() -> None:
    def skip_the_model(parts: Parts) -> None:
        # Somebody else fills the risk, but only if they answer.
        ask_for_risk(parts)
        parts.step("check_sanctions")["next"] = "analyst_check"
        parts.spec["steps"].remove(parts.step("assess"))
        parts.spec["tools"].remove(parts.tool("open_case"))
        parts.spec["steps"].remove(parts.step("open_case"))
        parts.step("analyst_check")["routes"] = {"escalate": "end", "clear": "end"}

    def ask_for_risk(parts: Parts) -> None:
        parts.ask_agent()
        gives = parts.cards["sanctions-check"]["outputSchema"]
        gives["properties"]["risk"] = {"type": "string", "enum": ["low", "medium", "high"]}
        gives["required"].append("risk")

    said = [finding.message for finding in compare(release(), release(skip_the_model)).findings]

    assert 'the result "risk" of a finished case may now be missing' in said


# The old release finishes its own cases, but callers and tool servers are shared.
STILL_BREAKING = {
    "field renamed",  # The tool result it comes from is renamed too.
    "field that callers send removed",
    "field no longer taken from callers",
    "required field added",
    "field made required",
    "tool gains a required input",
    "optional input made required",
    "tool accepts less",
    "tool loses an output",
    "output may be missing",
    "API scope changed",
    "another agent needs more",
    "another agent says less",
}


@pytest.mark.parametrize("name", RULES)
def test_rule_side_by_side(name: str) -> None:
    rule = RULES[name]
    old, new = release(rule.before), release(rule.change)
    in_place = compare(old, new, rule.paused)

    plan = compare(old, new, rule.paused, side_by_side=True)

    assert plan.has(BREAKING) == (name in STILL_BREAKING)
    # Callers see the same release either way, so the version says the same.
    assert plan.needed == in_place.needed
    assert len(plan.findings) == len(in_place.findings)


def test_an_answer_that_is_gone_may_still_be_sent_to_a_new_case() -> None:
    def answers(*values: str) -> Change:
        def change(parts: Parts) -> None:
            parts.state["verdict"] = {"type": "enum", "values": list(values)}
            parts.step("analyst_check")["output"] = ["verdict"]
            routes = {"escalate": "open_case"}
            parts.step("analyst_check")["routes"] = {v: routes.get(v, "end") for v in values}

        return change

    old, new = release(answers("clear", "escalate")), release(answers("dismiss", "escalate"))
    for side_by_side, verdict in ((False, BREAKING), (True, WARNING)):
        plan = compare(old, new, side_by_side=side_by_side)
        said = [f.verdict for f in plan.findings if "answer" in f.message]
        assert verdict in said, plan.findings


def test_a_write_can_never_lose_its_approval() -> None:
    """The validator lets this through, because a read needs no approval."""

    def relabel(parts: Parts) -> None:
        parts.spec["tools"][-1] = {"name": "open_case", "server": "bank", "access": "read"}

    parts = Parts()
    relabel(parts)
    with pytest.raises(AssertionError, match="only a write needs"):
        parts.release()
    # Also without the key that gives it away.
    for each in (parts, old := Parts()):
        del each.takes("open_case")["properties"]["idempotency_key"]
        each.takes("open_case")["required"].remove("idempotency_key")
    old.takes("open_case")["properties"]["idempotency_key"] = {"type": "string"}

    plan = compare(old.release(), parts.release(), {})

    assert plan.findings[0].verdict is BLOCKED
    assert plan.findings[0].message == "write tool open_case loses its approval step"
    assert compare(old.release(), parts.release(), side_by_side=True).has(BLOCKED)


def test_a_plan_counts_the_cases_it_would_strand() -> None:
    plan = compare(release(), release(rename_approval), {"analyst_check": 7, "other": 5})

    [finding] = plan.findings
    assert finding.reason == "7 of 12 paused cases wait there and cannot resume"
    assert finding.fix == "declare the rename under moves: {from: analyst_check, to: human_review}"


def test_two_candidates_are_not_called_a_rename() -> None:
    def split(parts: Parts) -> None:
        parts.rename_step("tidy", "tidy_one")
        step = {"id": "tidy_two", "type": "code", "function": "rules.tidy"}
        parts.add_step(step, after="tidy_one")

    said = [f.message for f in compare(release(new_step), release(new_step, split)).findings]

    assert 'step "tidy" removed' in said
    assert not any("renamed" in message for message in said)


@pytest.mark.parametrize(
    ("change", "version", "lowest"),
    [
        (rename_approval, "1.9.0", "2.0.0"),
        (rename_approval, "2.0.0", None),
        (new_step, "1.0.9", "1.1.0"),
        (new_step, "1.1.0", None),
        (new_step, "2.0.0", None),
        (RULES["prompt changed"].change, "1.0.0", "1.0.1"),
        (RULES["prompt changed"].change, "1.0.1", None),
        (RULES["prompt changed"].change, "0.9.0", "1.0.1"),
        (lambda parts: None, "1.0.0", None),
        (lambda parts: None, "0.9.0", "1.0.1"),
    ],
)
def test_the_version_must_be_high_enough(change: Change, version: str, lowest: str | None) -> None:
    plan = compare(release(), release(change, lambda parts: parts.spec.update(version=version)))

    problem = f"version {version} is too low: it must be at least {lowest}" if lowest else None
    assert plan.version_problem == problem
