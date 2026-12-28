"""Works out where every tool input comes from, or why the agent cannot work.

A tool input takes the state field of the same name, and a tool result fills it.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

from forge.generate.contracts import KEY, Contract, Kind, kind_of_field
from forge.spec.models import END, ApprovalStep, CodeStep, LlmStep, Step, ToolsStep, targets
from forge.spec.normal import NormalSpec


@dataclass(frozen=True)
class Input:
    name: str
    # Whether the field always has a value by now.
    certain: bool
    # Whether an earlier call in the same step may have set it.
    from_this_step: bool = False


@dataclass(frozen=True)
class Call:
    tool: str
    inputs: list[Input]
    key: bool
    outputs: list[str]
    maybe: list[str]


@dataclass
class Bound:
    calls: dict[str, list[Call]] = field(default_factory=dict)
    # What each approval shows the analyst. Missing if no write waits for it.
    shown: dict[str, list[Input]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def in_order(spec: NormalSpec) -> list[Step]:
    """Every step, nearest to the start first. The order in the YAML file has no meaning."""
    names = [spec.start]
    for name in names:
        names += dict.fromkeys(n for n in _after(spec.steps[name]) if n not in (END, *names))
    return [spec.steps[name] for name in names]


def bind(spec: NormalSpec, contracts: dict[str, Contract]) -> Bound:
    bound = Bound()
    bound.problems += _contract_problems(spec, contracts)
    if bound.problems:
        return bound

    ready = always_set(spec, contracts)
    for step in in_order(spec):
        if isinstance(step, ToolsStep):
            bound.calls[step.id] = list(_calls(step, spec, contracts, ready[step.id], bound))
    for step in in_order(spec):
        if isinstance(step, ApprovalStep):
            tools = [n for n, tool in sorted(spec.tools.items()) if tool.approval == step.id]
            if tools:
                names = {n for tool in tools for n in bindable(contracts[tool], spec)}
                bound.shown[step.id] = [
                    Input(n, n in ready[step.id]) for n in sorted(names - set(step.output))
                ]
            for tool in tools:
                bound.notes += _changes_after(step, tool, spec, contracts)
    return bound


def _contract_problems(spec: NormalSpec, contracts: dict[str, Contract]) -> Iterator[str]:
    kinds = {name: kind_of_field(f) for name, f in spec.state.items()}
    for name, contract in sorted(contracts.items()):
        writes = spec.tools[name].access == "write"
        if writes and KEY not in contract.inputs:
            yield (
                f'write tool "{name}" takes no "{KEY}", so a retry after a crash could write twice'
            )
        if not writes and KEY in contract.inputs:
            yield (
                f'"{name}" takes an "{KEY}", which only a write needs: '
                "give it access: write and an approval"
            )
        for given in sorted(contract.inputs):
            if given == KEY:
                continue
            if given not in spec.state:
                if given in contract.required:
                    yield f'"{name}" needs "{given}", and there is no state field with that name'
            elif not kinds[given].fits(contract.inputs[given]):
                yield f'"{name}" does not accept every value "{given}" can have'
        for result in sorted(contract.outputs.keys() & spec.state.keys()):
            if not _may_be(contract.outputs[result], kinds[result]):
                yield f'"{name}" returns a "{result}" of another type than the state field'


def _may_be(result: Kind, wanted: Kind) -> bool:
    """Whether a result can be right. The agent checks each real value when it arrives."""
    if result.values is not None and wanted.values is not None:
        return not set(result.values).isdisjoint(wanted.values)
    return result.fits(Kind(wanted.types)) or Kind(wanted.types).fits(result)


def _calls(
    step: ToolsStep, spec: NormalSpec, contracts: dict[str, Contract], ready: set[str], bound: Bound
) -> Iterator[Call]:
    ready = set(ready)
    touched: set[str] = set()
    for name in step.use:
        contract = contracts[name]
        inputs = []
        for given in bindable(contract, spec):
            if given in contract.required and given not in ready:
                bound.problems.append(
                    f'"{name}" needs "{given}", which may not be set when "{step.id}" runs: '
                    "mark it as required, give it a default, or set it in an earlier step"
                )
            inputs.append(Input(given, given in ready, given in touched))
        saved = contract.outputs.keys() & spec.state.keys()
        for lost in sorted(contract.outputs.keys() - saved):
            bound.notes.append(f'"{name}" returns "{lost}", which no state field keeps')
        yield Call(
            name,
            inputs,
            KEY in contract.inputs,
            sorted(saved & contract.certain),
            sorted(saved - contract.certain),
        )
        ready = ready_after(ready, contract, spec)
        touched |= saved


def bindable(contract: Contract, spec: NormalSpec) -> list[str]:
    return sorted((contract.inputs.keys() & spec.state.keys()) - {KEY})


def ready_after(ready: set[str], contract: Contract, spec: NormalSpec) -> set[str]:
    """A result that may be missing clears its field, unless the field has a default."""
    defaults = {name for name, f in spec.state.items() if f.default is not None}
    cleared = contract.outputs.keys() - contract.certain - defaults
    return (ready - cleared) | (contract.certain & spec.state.keys())


def _writes(step: Step, contracts: dict[str, Contract]) -> set[str]:
    if isinstance(step, ToolsStep):
        return {name for tool in step.use for name in contracts[tool].outputs}
    return set(step.output) if isinstance(step, LlmStep | CodeStep | ApprovalStep) else set()


def always_set(
    spec: NormalSpec,
    contracts: dict[str, Contract],
    start: str | None = None,
    given: set[str] | None = None,
) -> dict[str, set[str]]:
    """For each step, the fields that have a value on every path that leads to it.

    A case can also start in the middle, with the fields it has by then.
    """
    if given is None:
        given = {n for n, f in spec.state.items() if f.required or f.default is not None}
    ready = {name: set(spec.state) for name in spec.steps}
    ready[start or spec.start] = set(given)
    changed = True
    while changed:
        changed = False
        for step in spec.steps.values():
            if isinstance(step, ToolsStep):
                leaves_with = ready[step.id]
                for tool in step.use:
                    leaves_with = ready_after(leaves_with, contracts[tool], spec)
            else:
                leaves_with = ready[step.id] | _writes(step, contracts)
            for after in _after(step):
                if after != END and not ready[after] <= leaves_with:
                    ready[after] &= leaves_with
                    changed = True
    return ready


def _changes_after(
    gate: ApprovalStep, tool: str, spec: NormalSpec, contracts: dict[str, Contract]
) -> Iterator[str]:
    """Steps that can still change what a write sends once the analyst has agreed to it."""
    sent = set(bindable(contracts[tool], spec)) - set(gate.output)
    between = reachable(gate.id, spec, stop=gate.id)
    for name in between:
        step = spec.steps[name]
        if isinstance(step, ToolsStep) and tool in step.use:
            changed = {
                n for t in step.use[: step.use.index(tool)] for n in contracts[t].outputs
            } & sent
        elif any(tool in _used(spec.steps[n]) for n in reachable(name, spec, stop=gate.id)):
            changed = _writes(step, contracts) & sent
        else:
            continue
        for each in sorted(changed):
            yield (
                f'"{name}" can change "{each}" after "{gate.id}", so "{tool}" may send '
                "something the analyst did not see"
            )


def _used(step: Step) -> list[str]:
    return step.use if isinstance(step, ToolsStep) else []


def reachable(start: str, spec: NormalSpec, stop: str | None = None) -> list[str]:
    """Every step that can run after this one, without passing the one to stop at."""
    found: list[str] = []
    queue = [start]
    for name in queue:
        for after in _after(spec.steps[name]):
            if after not in (END, stop) and after not in found:
                found.append(after)
                queue.append(after)
    return found


def _after(step: Step) -> list[str]:
    if isinstance(step, ApprovalStep):
        return [step.routes[answer] for answer in sorted(step.routes)]
    return targets(step)
