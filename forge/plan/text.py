"""Says in words what a plan found."""

from collections.abc import Mapping

from forge.plan.check import Plan, compare
from forge.plan.findings import Verdict


def result(plan: Plan) -> str:
    if plan.is_blocked:
        return "BLOCKED"
    return "WARNINGS" if plan.needs_a_look else "SAFE"


def describe(plan: Plan) -> str:
    """Every finding, the version it needs and the result."""
    lines = []
    for finding in plan.findings:
        lines.append(f"{finding.verdict.value:<11}{finding.message}")
        if finding.reason:
            lines.append(f"{'':<11}{finding.reason}")
        if finding.fix:
            lines.append(f"{'':<11}fix: {finding.fix}")
    if not plan.findings:
        lines.append("No changes")
    if plan.has(Verdict.BEHAVIOUR):
        lines += ["", "BEHAVIOUR means answers may differ. The two releases were not compared."]
    lines += ["", f"Version needed: {plan.needed.name if plan.needed else 'any'}"]
    if plan.version_problem:
        lines.append(f"BLOCKED: {plan.version_problem}")
    else:
        lines.append(f"Result: {result(plan)}")
    return "\n".join(lines)


def places(waiting: Mapping[str, int]) -> str:
    return ", ".join(f'{count} at "{step}"' for step, count in waiting.items()) or "none"


def fits_beside(plan: Plan, waiting: Mapping[str, int] | None = None) -> bool:
    """Whether a blocked release could still run next to the old one."""
    beside = compare(plan.old, plan.new, waiting, side_by_side=True)
    return plan.is_blocked and not beside.is_blocked
