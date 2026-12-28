"""The contract check: may this release replace that one?"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from forge.lock.release import Release, numbers
from forge.plan.fields import field_rules
from forge.plan.findings import Bump, Finding, Verdict
from forge.plan.settings import setting_rules
from forge.plan.steps import step_rules
from forge.plan.tools import tool_rules
from forge.plan.upgrade import Upgrade

ORDER = list(Verdict)


@dataclass(frozen=True)
class Plan:
    old: Release
    new: Release
    findings: list[Finding]
    needed: Bump | None
    side_by_side: bool = False

    @property
    def version_problem(self) -> str | None:
        old, new = numbers(self.old.spec.version), numbers(self.new.spec.version)
        if self.needed is None and new >= old:
            return None
        parts = {Bump.MAJOR: 1, Bump.MINOR: 2, Bump.PATCH: 3, None: 3}[self.needed]
        if new[:parts] > old[:parts]:
            return None
        lowest = [*old[: parts - 1], old[parts - 1] + 1, 0, 0][:3]
        wanted = ".".join(map(str, lowest))
        return f"version {self.new.spec.version} is too low: it must be at least {wanted}"

    def has(self, *verdicts: Verdict) -> bool:
        return any(finding.verdict in verdicts for finding in self.findings)

    @property
    def is_blocked(self) -> bool:
        return self.has(Verdict.BLOCKED, Verdict.BREAKING) or self.version_problem is not None

    @property
    def needs_a_look(self) -> bool:
        return self.has(Verdict.WARNING, Verdict.BEHAVIOUR)


def compare(
    old: Release,
    new: Release,
    paused: Mapping[str, int] | None = None,
    side_by_side: bool = False,
) -> Plan:
    """Judge an upgrade. Without counts of paused cases, every approval may have some.

    Side by side, the old release stays until its own cases are finished.
    """
    if old.spec.name != new.spec.name:
        raise ValueError(f'"{old.spec.name}" and "{new.spec.name}" are different agents')
    findings = _judge(Upgrade(old, new, paused))
    # A version says what a release may break, whether or not a case is waiting today.
    versioned = findings if paused is None else [*findings, *_judge(Upgrade(old, new))]
    needed = max((f.bump for f in versioned), default=None)
    if side_by_side:
        findings = _worst_first(finding.side_by_side() for finding in findings)
    return Plan(old, new, findings, needed, side_by_side)


def _judge(up: Upgrade) -> list[Finding]:
    rules = (step_rules, field_rules, tool_rules, setting_rules)
    return _worst_first(dict.fromkeys(finding for rule in rules for finding in rule(up)))


def _worst_first(findings: Iterable[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda finding: ORDER.index(finding.verdict))
