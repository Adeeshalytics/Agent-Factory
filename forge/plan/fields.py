"""Rules for the state, seen from a case that was saved by the old release."""

from collections.abc import Iterator

from forge.generate.bind import always_set, bind, bindable, reachable, ready_after
from forge.generate.contracts import kind_of_field
from forge.lock.release import Release
from forge.plan.findings import Finding, behaviour, breaking, for_cases, safe, warning
from forge.plan.upgrade import Upgrade
from forge.spec.models import ApprovalStep, CodeStep, LlmStep, StateField, ToolsStep

BY_NAME = "a saved case keeps the value under the old name, and the new release drops it"
STILL_SENT = "callers still send it with a new case, and the new release refuses that"


def field_rules(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec.state, up.new.spec.state
    for name in sorted(old.keys() - new.keys()):
        if name in up.renamed_fields:
            message = f'state field "{name}" renamed to "{up.renamed_fields[name]}"'
            finding = breaking(message, BY_NAME, f'keep the name "{name}"')
            yield finding if old[name].required else for_cases(finding)
        elif old[name].required:
            yield breaking(f'state field "{name}" removed', STILL_SENT, f'keep "{name}"')
        else:
            yield for_cases(_removed(up, name))
    for name in sorted(new.keys() - old.keys() - set(up.renamed_fields.values())):
        yield _added(name, new[name])
    for name in sorted(old.keys() & new.keys()):
        yield from _changed(name, old[name], new[name])
    yield from _missing(up)


def _removed(up: Upgrade, name: str) -> Finding:
    message = f'state field "{name}" removed'
    erased = "its value is erased from a case as soon as the new release saves it"
    if users := _later_users(up, name):
        steps = ", ".join(f'"{user}"' for user in users)
        return breaking(
            message,
            f"{steps} may still use it after a pause, and {erased}, so going back does not help",
            f'keep "{name}" until those cases are finished',
        )
    return warning(message, f"no paused case needs it any more, but {erased}")


def _later_users(up: Upgrade, field: str) -> list[str]:
    """Steps of the old release that a waiting case has yet to run and that use the field."""
    spec = up.old.spec
    found = []
    for name in up.waiting:
        at = up.old_names[name]
        found += [step for step in (at, *reachable(at, spec)) if _reads(up.old, step, field)]
    return list(dict.fromkeys(found))


def _reads(release: Release, name: str, field: str) -> bool:
    spec, step = release.spec, release.spec.steps[name]
    if isinstance(step, ToolsStep):
        return any(field in bindable(release.contracts[tool], spec) for tool in step.use)
    if isinstance(step, ApprovalStep):
        guarded = [n for n, tool in spec.tools.items() if tool.approval == name]
        shown = {n for tool in guarded for n in bindable(release.contracts[tool], spec)}
        return field in step.output or field in shown or not guarded
    # The model and custom code are given every field.
    return isinstance(step, LlmStep | CodeStep)


def _added(name: str, field: StateField) -> Finding:
    if field.required and field.default is None:
        return breaking(
            f'required state field "{name}" added without a default',
            "saved cases do not have it, and callers do not send it",
            "give it a default, or leave it optional",
        )
    return safe(f'state field "{name}" added', adds=True)


def _changed(name: str, old: StateField, new: StateField) -> Iterator[Finding]:
    before, after = kind_of_field(old), kind_of_field(new)
    if not before.fits(after):
        lost = sorted(set(old.values or []) - set(new.values or []))
        if old.values and new.values:
            message = f'state field "{name}" no longer allows {", ".join(lost)}'
        else:
            message = f'state field "{name}" narrowed from {old.type} to {new.type}'
            if not after.fits(before):
                message = f'state field "{name}" changed from {old.type} to {new.type}'
        finding = breaking(message, "a saved case can hold a value the new release refuses")
        # Callers send a required field, and may send such a value with a new case too.
        yield finding if old.required else for_cases(finding)
    elif before != after:
        yield safe(f'state field "{name}" now allows more values', adds=True)
    if new.required and not old.required:
        if new.default is None:
            yield breaking(
                f'state field "{name}" is now required and has no default',
                "callers and saved cases may not have it",
                "give it a default, or leave it optional",
            )
        else:
            yield safe(f'state field "{name}" is now required, with a default')
    elif old.required and not new.required:
        yield breaking(f'state field "{name}" is no longer required', STILL_SENT)
    if old.default != new.default:
        yield behaviour(f'the default of state field "{name}" changed')


def _missing(up: Upgrade) -> Iterator[Finding]:
    """Fields the new release counts on, that a case paused by the old one never got.

    A new step before the approval can set a field for the steps after it. A case that is
    already waiting has passed the place where that step now is.
    """
    old, new, contracts = up.old.spec, up.new.spec, up.new.contracts
    # Defaults are filled in when a field is read, so they are not part of a saved case.
    bare = {n: field.model_copy(update={"default": None}) for n, field in old.state.items()}
    saved = always_set(old.model_copy(update={"state": bare}), up.old.contracts)
    filled = {name for name, field in new.state.items() if field.default is not None}
    # These have a finding of their own.
    reported = {n for n, f in new.state.items() if f.required} | set(up.renamed_fields.values())
    bound = bind(new, contracts)

    lacking: dict[tuple[str, str], list[str]] = {}
    for name in up.waiting:
        if name not in up.kept:
            continue
        start = up.kept[name]
        given = (saved[up.old_names[name]] & new.state.keys()) | filled | reported
        ready = always_set(new, contracts, start, given)
        for step in (start, *reachable(start, new)):
            has = ready[step]
            needs = [each.name for each in bound.shown.get(step, []) if each.certain]
            missing = set(needs) - has
            for call in bound.calls.get(step, []):
                missing |= {each.name for each in call.inputs if each.certain} - has
                has = ready_after(has, contracts[call.tool], new)
            for field in sorted(missing):
                lacking.setdefault((step, field), []).append(name)
    for (step, field), names in lacking.items():
        where = ", ".join(f'"{name}"' for name in names)
        finding = breaking(
            f'"{step}" needs "{field}", which a case paused at {where} may not have',
            "the old release does not set it before that point, so the case would fail",
            f'give "{field}" a default, or set it after {where}',
        )
        yield for_cases(finding)
