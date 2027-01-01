"""Judges a branch before it is merged: may its agents replace the releases of the other branch?

Only the lock files of the other branch count as released. A branch could change its own, or add one
in between that hides what the next one breaks.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from forge.apply.images import DeployError, run
from forge.generate.build import GenerateError
from forge.lock.release import FOLDER, LockError, Release, current, numbers, parse_lock, read_lock
from forge.plan.check import Plan, compare
from forge.plan.text import describe, fits_beside, result
from forge.spec.load import SpecError

RESULTS = ("BLOCKED", "WARNINGS", "SAFE")  # Worst first.
LABEL = "side-by-side"
EXPLAINED = {
    "BLOCKED": "An agent cannot replace its last release as it is.",
    "WARNINGS": "No rule forbids it, but somebody should look at the warnings.",
    "SAFE": "Nothing here breaks the last release of an agent.",
}

Test = Callable[[Path, Plan], Plan]


@dataclass(frozen=True)
class Review:
    """What a branch does to one agent."""

    agent: str
    change: str
    result: str
    text: str
    # Whether it is only blocked because it was not said that both releases should run.
    fits_beside: bool = False


def review(root: Path, folder: str, base: str, side_by_side: bool, test: Test) -> list[Review]:
    """Compare every agent in this folder with its last release on another branch."""
    released = releases_at(root, folder, base)
    found, seen = [], set()
    for spec in sorted((root / folder).glob("*/agent.yaml")):
        try:
            new = current(spec)
            seen.add(new.spec.name)
            old = released.get(new.spec.name)
            found.append(
                _judge(spec, old, new, side_by_side, test)
                if old
                else Review(new.spec.name, new.spec.version, "SAFE", "This is its first release.")
            )
        except (SpecError, GenerateError, LockError) as error:
            # Nobody knows which agent it is, so it is not reported as removed either.
            seen |= {name for name, locks in released.items() if spec.parent.name == name}
            found.append(Review(spec.parent.name, "", "BLOCKED", str(error)))
    for name in sorted(released.keys() - seen):
        last = max(released[name], key=numbers)
        text = "The agent is gone. Releases that run stay, but nobody can upgrade them from here."
        found.append(Review(name, f"{last} -> none", "WARNINGS", text))
    if not found:
        raise LockError(f"there is no agent in {root / folder}, here or at {base}")
    return found


def _judge(
    spec: Path, released: dict[str, Release], new: Release, side_by_side: bool, test: Test
) -> Review:
    old = released[max(released, key=numbers)]
    plan = compare(old, new, side_by_side=side_by_side)
    if plan.needs_a_look and not plan.is_blocked:
        plan = test(spec, plan)
    text, verdict = describe(plan), result(plan)
    if changed := _changed_locks(spec.parent, released):
        verdict = "BLOCKED"
        text += f"\nBLOCKED: a lock never changes, but {', '.join(changed)} did"
    return Review(
        new.spec.name,
        f"{old.spec.version} -> {new.spec.version}",
        verdict,
        text,
        fits_beside=not changed and fits_beside(plan),
    )


def _changed_locks(folder: Path, released: dict[str, Release]) -> list[str]:
    changed = []
    for version in sorted(released, key=numbers):
        path = folder / FOLDER / f"{version}.lock"
        try:
            same = read_lock(path).hash == released[version].hash
        except LockError:
            same = False
        if not same:
            changed.append(path.name)
    return changed


def releases_at(root: Path, folder: str, commit: str) -> dict[str, dict[str, Release]]:
    """The locked releases of every agent on a branch or commit, by name and version."""
    git = ("-C", str(root))
    try:
        listed = run("git", *git, "ls-tree", "-r", "-z", "--name-only", commit, "--", f"{folder}/")
        found: dict[str, dict[str, Release]] = {}
        for path in listed.split("\0"):
            if re.fullmatch(rf"{re.escape(folder)}/[^/]+/{FOLDER}/[^/]+\.lock", path):
                text = run("git", *git, "show", f"{commit}:./{path}")
                lock = parse_lock(text, f"{commit}:{path}")
                found.setdefault(lock.spec.name, {})[lock.spec.version] = lock
    except DeployError as error:
        raise LockError(str(error)) from error
    return found


def worst(reviews: Sequence[Review]) -> str:
    return min((each.result for each in reviews), key=RESULTS.index, default="SAFE")


def to_markdown(reviews: Sequence[Review]) -> str:
    """The comment on a pull request."""
    verdict = worst(reviews)
    parts = [f"## Upgrade check: {verdict}", EXPLAINED[verdict]]
    for each in reviews:
        title = f"{each.agent} {each.change}".strip()
        # Longer than any fence in the text, which comes from the branch.
        fence = "`" * max([3, *(len(ticks) + 1 for ticks in re.findall("`+", each.text))])
        parts += [f"### {title}: {each.result}", f"{fence}text\n{each.text}\n{fence}"]
        if each.fits_beside:
            parts.append(
                "It can run next to the old release, which then finishes its own cases. "
                f"If that is the plan, add the label `{LABEL}`."
            )
    return "\n\n".join(parts) + "\n"
