"""What an upgrade does to each step and field, worked out once for all the rules."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from forge.generate.contracts import KEY
from forge.lock.release import Release
from forge.spec.models import END, ApprovalStep, CodeStep, LlmStep, Step, ToolsStep


@dataclass(frozen=True)
class Upgrade:
    old: Release
    new: Release
    # How many cases wait at each step of the old release, or None if nobody has looked.
    paused: Mapping[str, int] | None = None

    @cached_property
    def old_names(self) -> dict[str, str]:
        """Every name a case can be saved under, and the old step it runs."""
        return {**{name: name for name in self.old.spec.steps}, **self.old.spec.moves}

    @cached_property
    def kept(self) -> dict[str, str]:
        """The saved names a case can still wake up under, and the new step it runs."""
        found = {}
        for name, step in self.old_names.items():
            target = name if name in self.new.spec.steps else self.new.spec.moves.get(name)
            if target is None:
                continue
            types = self.old.spec.steps[step].type, self.new.spec.steps[target].type
            # An answer can only reach a step that asks for one.
            if types[0] == types[1] or "approval" not in types:
                found[name] = target
        return found

    @cached_property
    def renamed(self) -> dict[str, str]:
        """Lost steps with exactly one new step that does the same work: probably a rename."""
        new = self.new.spec
        taken = {*self.old.spec.steps, *new.moves.values()}
        added = {name: _work(step) for name, step in new.steps.items() if name not in taken}
        lost = {n: _work(s) for n, s in self.old.spec.steps.items() if n not in self.kept}
        return only_matches(lost, added)

    @cached_property
    def now(self) -> dict[str, str]:
        """What each old step is called in the new release, as far as anyone can tell."""
        kept = {name: step for name, step in self.kept.items() if name in self.old.spec.steps}
        return {**self.renamed, **kept, END: END}

    @cached_property
    def renamed_fields(self) -> dict[str, str]:
        """Lost fields with exactly one new field that is set and read in the same places."""
        old, new = self.old.spec.state, self.new.spec.state
        lost = {n: use for n in old if n not in new and (use := _use(self.old, n, self.now))}
        added = {n: use for n in new if n not in old and (use := _use(self.new, n, {}))}
        return only_matches(lost, added)

    @cached_property
    def waiting(self) -> list[str]:
        """The saved names to expect cases under. Without a count, every approval."""
        steps = self.old.spec.steps
        if self.paused is None:
            return [n for n, s in self.old_names.items() if steps[s].type == "approval"]
        return [name for name in self.old_names if self.paused.get(name, 0) > 0]


def only_matches(lost: dict[str, Any], added: dict[str, Any]) -> dict[str, str]:
    """Pairs that are alike and have no other candidate on either side."""
    pairs = {}
    for name, value in lost.items():
        candidates = [other for other, new in added.items() if new == value]
        rivals = [other for other, old in lost.items() if old == value]
        if len(candidates) == 1 and rivals == [name]:
            pairs[name] = candidates[0]
    return pairs


def _work(step: Step) -> dict[str, Any]:
    if isinstance(step, ApprovalStep):
        return {"type": step.type, "answers": sorted(step.routes)}
    return step.model_dump(exclude={"id", "next", "prompt"})


def _use(release: Release, field: str, step_names: Mapping[str, str]) -> Any:
    """Where a field is set and read by name. None if nothing shows what it is for."""
    spec = release.spec
    sets, reads = set(), set()
    for name, step in spec.steps.items():
        if isinstance(step, ToolsStep):
            for tool in step.use:
                contract = release.contracts[tool]
                if field in contract.outputs:
                    sets.add((step_names.get(name, name), tool))
                if field in contract.inputs and field != KEY:
                    reads.add((step_names.get(name, name), tool))
        elif isinstance(step, LlmStep | CodeStep | ApprovalStep) and field in step.output:
            sets.add((step_names.get(name, name), ""))
    if not (sets or reads or spec.state[field].required):
        return None
    return spec.state[field].model_dump(), sorted(sets), sorted(reads)
