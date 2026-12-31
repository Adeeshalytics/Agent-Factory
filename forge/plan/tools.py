"""Rules for tools and for other agents. A case may still call them the way the old release did,
after a rollback or while both releases run, so both directions count."""

import json
from collections.abc import Iterator
from typing import Any

from forge.generate.bind import bind, bindable
from forge.generate.contracts import KEY, Schema, ask
from forge.plan.findings import Finding, behaviour, blocked, breaking, for_cases, safe, warning
from forge.plan.upgrade import Upgrade
from forge.spec.models import ApprovalStep, ToolsStep

OLD_CALLS = "the old release does not send it, so its cases would fail"
NOTES = {"title", "description", "examples", "$comment"}
NAMED = {"properties", "patternProperties", "$defs", "definitions"}


def tool_rules(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.tools, up.new.spec.tools
    for name in sorted(old.keys() - new.keys()):
        yield behaviour(f"tool {name} is no longer used")
    for name in sorted(new.keys() - old.keys()):
        yield behaviour(f"new {new[name].access} tool {name}", adds=True)
    for name in sorted(old.keys() & new.keys()):
        yield from _access(up, name)
        if old[name].server != new[name].server:
            servers = f'"{old[name].server}" to "{new[name].server}"'
            yield warning(f"tool {name} moved from server {servers}")
        before, after = up.old.tools[name], up.new.tools[name]
        yield from _contract(up, name, f"tool {name}", before, after)
    for card in sorted(up.old.agents.keys() & up.new.agents.keys()):
        before, after = up.old.agents[card], up.new.agents[card]
        yield from _contract(up, ask(card), f"agent {card}", before, after)
    yield from _unseen(up)


def _unseen(up: Upgrade) -> Iterator[Finding]:
    """Values that a write would now send, although nobody who approved it has seen them.

    The check before a write compares it with what the person was shown, so it would be refused.
    """
    old, new = up.old.spec, up.new.spec
    shown = bind(old, up.old.contracts).shown
    for name in up.waiting:
        step = old.steps[up.old_names[name]]
        if isinstance(step, ApprovalStep) and name in up.kept:
            gates = {step.id: up.kept[name]}
        elif isinstance(step, ToolsStep):
            # It may have failed after the approval.
            asked = {old.tools[tool].approval for tool in step.use} - {None}
            gates = {gate: up.now[gate] for gate in asked if gate in up.now}
        else:
            continue
        for before, now in gates.items():
            # Without a write behind it, an approval shows everything the case knows.
            seen = {each.name for each in shown[before]} if before in shown else {*old.state}
            output = {
                n for s in new.steps.values() if s.id == now for n in getattr(s, "output", [])
            }
            for tool in sorted(n for n, each in new.tools.items() if each.approval == now):
                sent = {*bindable(up.new.contracts[tool], new)} - seen - output
                for field in sorted(sent):
                    message = f'whoever approves a case at "{before}" was not shown "{field}"'
                    reason = f"{tool} would now send it, so the write is refused"
                    yield for_cases(breaking(message, reason, "wait until these cases are over"))


def _contract(
    up: Upgrade, name: str, what: str, before: Schema, after: Schema
) -> Iterator[Finding]:
    said = [*_inputs(up, name, what), *_outputs(up, name, what), *_rest(before, after, what)]
    yield from said
    if not said and _sorted(before) != _sorted(after):
        yield warning(f"{what} changed in a way the rules do not know")


def _access(up: Upgrade, name: str) -> Iterator[Finding]:
    old, new = up.old.spec.tools[name], up.new.spec.tools[name]
    if old.access == "write" and (new.access == "read" or new.approval is None):
        yield blocked(
            f"write tool {name} loses its approval step",
            "it could then write without a person agreeing to it",
            "keep access: write and name an approval step",
        )
    elif old.access != new.access:
        yield behaviour(f'tool {name} is now a write and waits for "{new.approval}"')
    elif old.approval is not None and up.now.get(old.approval, old.approval) != new.approval:
        yield warning(
            f'write tool {name} now waits for "{new.approval}", not "{old.approval}"',
            "check that the same people still decide",
        )


def _inputs(up: Upgrade, name: str, what: str) -> Iterator[Finding]:
    old, new = up.old.contracts[name], up.new.contracts[name]
    for given in sorted(new.required - old.required):
        if given in old.inputs:
            yield breaking(f'{what}: field "{given}" is now required', OLD_CALLS)
        else:
            yield breaking(f'{what}: new required field "{given}"', OLD_CALLS)
    for given in sorted(new.inputs.keys() - old.inputs.keys() - new.required):
        if given in up.new.spec.state and given != KEY:
            yield behaviour(f'{what}: new optional field "{given}", which is now sent')
        else:
            yield safe(f'{what}: new optional field "{given}"', adds=True)
    for given in sorted(old.required & new.inputs.keys() - new.required):
        yield safe(f'{what}: field "{given}" is now optional')
    for given in sorted(old.inputs.keys() - new.inputs.keys()):
        message = f'{what}: field "{given}" removed'
        if given not in up.old.spec.state and given != KEY:
            yield safe(message, "it was never sent")
        elif not new.takes_more:
            yield breaking(message, "calls that still send it are refused")
        else:
            yield warning(message, "the old release still sends it")
    for given in sorted(old.inputs.keys() & new.inputs.keys()):
        if not old.inputs[given].fits(new.inputs[given]):
            message = f'{what}: field "{given}" accepts less than before'
            yield breaking(message, "a saved case can hold a value that is now refused")
        elif old.inputs[given].nullable and not new.inputs[given].nullable:
            yield safe(f'{what}: field "{given}" refuses null', "null is never sent")
        elif old.inputs[given] != new.inputs[given]:
            yield safe(f'{what}: field "{given}" accepts more than before', adds=True)


def _outputs(up: Upgrade, name: str, what: str) -> Iterator[Finding]:
    old, new = up.old.contracts[name], up.new.contracts[name]
    for result in sorted(old.outputs.keys() | new.outputs.keys()):
        subject = f'{what}: result "{result}"'
        if result not in old.outputs:
            if result in up.new.spec.state:
                yield behaviour(f"{subject} is new and is now kept", adds=True)
            else:
                yield safe(f"{subject} is new", adds=True)
        elif result not in up.old.spec.state:
            if old.outputs[result] != new.outputs.get(result):
                yield safe(f"{subject} changed or was removed", "the old release never kept it")
        elif result not in new.outputs:
            yield breaking(f"{subject} removed", "the old release expects it")
        else:
            if result in old.given - new.given:
                yield breaking(f"{subject} may now be missing", "the old release needs it")
            elif result in new.given - old.given:
                yield safe(f"{subject} is now always given")
            if not new.outputs[result].fits(old.outputs[result]):
                message = f"{subject} can hold values it could not before"
                yield warning(message, "the old release may refuse them")
            elif old.outputs[result] != new.outputs[result]:
                yield safe(f"{subject} changed, and the old release accepts all of it")


def _rest(old: Schema, new: Schema, what: str) -> Iterator[Finding]:
    """What the rules above do not understand, such as a pattern, must not pass in silence."""
    for side, word in (("inputSchema", "field"), ("outputSchema", "result")):
        before, after = old.get(side) or {}, new.get(side) or {}
        shared = before.get("properties", {}).keys() & after.get("properties", {}).keys()
        changed = [f'{word} "{n}"' for n in sorted(shared) if _rules(before, n) != _rules(after, n)]
        if _rules(before) != _rules(after):
            changed.append(f"the {word}s as a whole")
        for each in changed:
            yield warning(
                f"{what}: the limits on {each} changed", "the rules cannot tell which way"
            )
    if _plain(old) == _plain(new) and _sorted(old) != _sorted(new):
        yield behaviour(f"the description of {what} changed")


def _rules(schema: Schema, name: str | None = None) -> Any:
    """The limits a schema sets on one property, or on none in particular.

    The parts other rules already compare are left out.
    """
    if name is None:
        known = {"properties", "required", "type", *NAMED}
        return {k: v for k, v in _plain(schema).items() if k not in known}
    found = _plain(schema["properties"][name])
    if "$ref" in json.dumps(found):
        return found, _plain({key: schema.get(key) for key in ("$defs", "definitions")})
    values = found.get("enum", [found.get("const", "")])
    known = {"type", "enum", "const"} if all(isinstance(v, str) for v in values) else {"type"}
    return {k: v for k, v in found.items() if k not in known}


def _plain(schema: Any) -> Any:
    """A schema without the text for people."""
    return _walk(schema, NOTES)


def _sorted(schema: Any) -> Any:
    return _walk(schema, set())


def _walk(schema: Any, leave_out: set[str], names: bool = False) -> Any:
    if isinstance(schema, list):
        return [_walk(item, leave_out) for item in schema]
    if not isinstance(schema, dict):
        return schema
    done = {}
    for key, value in schema.items():
        # Under "properties" a key is a name somebody chose, even if it is "title".
        if not names and key in leave_out:
            continue
        if not names and key in ("required", "enum", "type") and isinstance(value, list):
            value = sorted(value, key=json.dumps)
        done[key] = _walk(value, leave_out, names=not names and key in NAMED)
    return done
