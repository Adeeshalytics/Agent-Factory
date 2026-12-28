"""Rules for steps and the ways between them."""

from collections.abc import Iterable, Iterator

from forge.plan.findings import Finding, Verdict, behaviour, breaking, for_cases, safe, warning
from forge.plan.upgrade import Upgrade
from forge.spec.models import (
    AgentStep,
    ApprovalStep,
    CodeStep,
    LlmStep,
    Step,
    ToolsStep,
)


def step_rules(up: Upgrade) -> Iterator[Finding]:
    old, new = up.old.spec, up.new.spec
    for name in up.old_names:
        if name not in up.kept:
            yield for_cases(_lost(up, name))
        elif name in old.steps and name not in new.steps:
            yield safe(f'step "{name}" renamed to "{up.kept[name]}"', "declared under moves")
        elif name in old.moves and name in new.moves and _is_empty(up, name):
            yield safe(f'the move from "{name}" can be removed', "no case is paused there")

    known = {*old.steps, *up.now.values()}
    for name, step in new.steps.items():
        if name not in known:
            yield behaviour(f'new step "{name}" ({step.type})', adds=True)

    for name, step in old.steps.items():
        if name in up.now:
            yield from _changed(up, step, new.steps[up.now[name]])
    if up.now.get(old.start, old.start) != new.start:
        yield behaviour(f'a case now starts at "{new.start}", not "{old.start}"')


def _is_empty(up: Upgrade, name: str) -> bool:
    return up.paused is not None and not up.paused.get(name)


def _lost(up: Upgrade, name: str) -> Finding:
    old, new = up.old.spec, up.new.spec
    step = old.steps[up.old_names[name]]
    keep = f'keep "{name}" until no case is paused there'
    if name in old.moves:
        message, fix = (
            f'the move from "{name}" was dropped',
            "keep it until no case is paused there",
        )
    elif name in new.steps:
        message = f'step "{name}" changed from {step.type} to {new.steps[name].type}'
        fix = "give the new step another name, and " + keep
    elif name in new.moves:
        message = f'step "{name}" is moved to "{new.moves[name]}", which is not an approval'
        if step.type != "approval":
            message = f'step "{name}" is moved to the approval "{new.moves[name]}"'
        fix = "move it to a step of the same type"
    elif name in up.renamed:
        message = f'step "{name}" renamed to "{up.renamed[name]}"'
        fix = f"declare the rename under moves: {{from: {name}, to: {up.renamed[name]}}}"
    else:
        message, fix = f'step "{name}" removed', keep

    if up.paused is None:
        if step.type == "approval":
            reason = "a case paused there could never resume, and nothing would report it"
            return breaking(message, reason, fix)
        return warning(message, "a case that failed there could not be retried", fix)
    if name in old.moves and _is_empty(up, name):
        return safe(message, "no case is paused there")
    here, everywhere = up.paused.get(name, 0), sum(up.paused.values())
    if here:
        reason = f"{here} of {everywhere} paused cases wait there and cannot resume"
        return breaking(message, reason, fix)
    return warning(message, "no case is paused there now, but one may be by the time you upgrade")


def _changed(up: Upgrade, old: Step, new: Step) -> Iterator[Finding]:
    name = f'"{new.id}"'
    if old.type != new.type:
        if old.id in up.kept:  # Otherwise the step counts as lost, and that says it all.
            yield behaviour(f"step {name} changed from {old.type} to {new.type}")
        return
    match old, new:
        case ToolsStep(), ToolsStep():
            if old.use != new.use:
                yield behaviour(f"{name} calls {_list(new.use)}, not {_list(old.use)}")
            yield from _write_keys(up, old, new)
        case LlmStep(), LlmStep():
            if up.old.spec.prompts[old.prompt] != up.new.spec.prompts[new.prompt]:
                yield behaviour(f"prompt changed in {name}")
            elif old.prompt != new.prompt:
                yield safe(f"the prompt of {name} moved to {new.prompt}")
        case CodeStep(), CodeStep():
            if old.function != new.function:
                yield behaviour(f"{name} runs {new.function}, not {old.function}")
        case AgentStep(), AgentStep():
            if old.card != new.card:
                yield behaviour(f'{name} asks the agent "{new.card}", not "{old.card}"')
        case ApprovalStep(), ApprovalStep():
            if gone := old.routes.keys() - new.routes.keys():
                finding = breaking(
                    f"{name} no longer accepts the answer {_list(sorted(gone))}",
                    "whoever answers a paused case may still send it",
                )
                # They may send it to a new case too.
                yield for_cases(finding, Verdict.WARNING)
    if isinstance(old, LlmStep | CodeStep | ApprovalStep) and isinstance(new, type(old)):
        renames = up.renamed_fields
        if sorted(renames.get(n, n) for n in old.output) != sorted(new.output):
            yield behaviour(f"{name} sets {_list(new.output)}, not {_list(old.output)}")

    before = {answer: up.now.get(to, to) for answer, to in _ways(old).items()}
    for answer, to in _ways(new).items():
        if answer in before and before[answer] != to:
            when = f' after "{answer}"' if answer else ""
            yield behaviour(f'{name} goes to "{to}"{when}, not "{before[answer]}"')


def _write_keys(up: Upgrade, old: ToolsStep, new: ToolsStep) -> Iterator[Finding]:
    """The key of a write holds its place in the step, so that must not change under a retry."""
    for tool in old.use:
        writes = up.old.spec.tools[tool].access == "write"
        if writes and tool in new.use and old.use.index(tool) != new.use.index(tool):
            message = f'"{tool}" is now call {new.use.index(tool) + 1} of "{new.id}"'
            reason = "a case that failed after this write would send it again under another key"
            fix = f'keep "{tool}" as call {old.use.index(tool) + 1}'
            stuck = up.paused is not None and up.paused.get(old.id, 0) > 0
            yield for_cases((breaking if stuck else warning)(message, reason, fix))


def _ways(step: Step) -> dict[str, str]:
    return step.routes if isinstance(step, ApprovalStep) else {"": step.next}


def _list(names: Iterable[str]) -> str:
    return ", ".join(f'"{name}"' for name in names) or "nothing"
