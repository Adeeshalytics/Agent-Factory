"""Replaces a running release with a new one, or leaves the old one running as it was.

The new release starts closed and saves nothing until it has passed its smoke test, so going back
before that loses nothing.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from forge.lock.release import LockError, Release, current, lock_path, read_lock
from forge.plan.check import Plan, compare

FORMAT = "plan/v1"

Tell = Callable[[str], None]


class ApplyError(Exception):
    """The upgrade did not happen."""


class NewPlanNeeded(ApplyError):
    """What was judged is not what is there now."""


class Agent(Protocol):
    def release(self) -> Release: ...
    def waiting(self) -> dict[str, int]: ...
    def problems(self) -> list[str]: ...
    def set_open(self, release: Release, is_open: bool) -> None: ...


class Deployer(Protocol):
    def build(self, release: Release) -> None: ...
    def has(self, release: Release) -> bool: ...
    def is_deployed(self) -> bool: ...
    def start(self, release: Release) -> None: ...


@dataclass(frozen=True)
class SavedPlan:
    """What somebody has looked at. Only that may be applied."""

    spec: str
    url: str
    new: str
    # Nothing for a first deployment.
    old: str | None
    findings: list[list[str]]

    def write(self, path: Path) -> None:
        text = json.dumps({"format": FORMAT, **vars(self)}, indent=2, ensure_ascii=False)
        path.write_text(text + "\n", encoding="utf-8", newline="\n")

    @staticmethod
    def read(path: Path) -> "SavedPlan":
        try:
            data: Any = json.loads(path.read_text(encoding="utf-8"))
            if data.pop("format") != FORMAT:
                raise ValueError
            return SavedPlan(**data)
        except OSError as error:
            raise ApplyError(f"{path}: cannot read the file: {error.strerror}") from error
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ApplyError(f"{path} is not a saved plan") from error


def findings_of(plan: Plan | None) -> list[list[str]]:
    """What a plan says, without the counts: more cases at a safe step change nothing."""
    return [[f.verdict.value, f.message] for f in plan.findings] if plan else []


def locked(spec: Path) -> Release:
    """The release of this spec, if it is locked and nothing has changed since."""
    release = current(spec)
    path = lock_path(spec.parent, release.spec.version)
    if not path.exists() or read_lock(path).hash != release.hash:
        raise LockError(f"{release.title} is not locked as it is now: run forge lock first")
    return release


def apply(saved: SavedPlan, new: Release, agent: Agent, deployer: Deployer, tell: Tell) -> None:
    if new.hash != saved.new:
        raise NewPlanNeeded("the new release has changed since the plan was made")
    old = agent.release() if deployer.is_deployed() else None
    if old is not None and old.hash == new.hash:
        # An earlier attempt may have stopped halfway.
        tell(f"{new.title} is already running")
        _check(new, agent)
        _open(new, agent, tell)
        return
    if (old.hash if old else None) != saved.old:
        raise NewPlanNeeded("another release is running than when the plan was made")

    tell(f"building {new.title}")
    deployer.build(new)
    if old is None:
        _deploy(new, agent, deployer, tell)
        _open(new, agent, tell)
        return
    if not deployer.has(old):
        raise ApplyError(f"the image of {old.title} is not here, so there would be no way back")

    replaced = False
    try:
        tell(f"closing {old.title}: new cases and answers have to wait")
        agent.set_open(old, False)
        waiting = agent.waiting()
        tell(f"{sum(waiting.values())} cases are waiting")
        fresh = compare(old, new, waiting)
        if fresh.is_blocked or findings_of(fresh) != saved.findings:
            raise NewPlanNeeded("the waiting cases have changed since the plan was made")
        replaced = True
        _deploy(new, agent, deployer, tell)
    except BaseException as error:
        _go_back(old, agent, deployer, replaced, tell, error)
        raise
    # From here on the new release may change cases, so there is no going back.
    _open(new, agent, tell)


def _deploy(new: Release, agent: Agent, deployer: Deployer, tell: Tell) -> None:
    tell(f"starting {new.title}")
    deployer.start(new)
    _check(new, agent)


def _open(new: Release, agent: Agent, tell: Tell) -> None:
    try:
        agent.set_open(new, True)
    except Exception as error:
        raise ApplyError(
            f"{new.title} is running and passed its smoke test, but may still be closed: {error}\n"
            "run forge apply again to open it"
        ) from error
    tell(f"{new.title} is open")


def _check(new: Release, agent: Agent) -> None:
    """The smoke test: the right release, the tools it was built for, and every waiting case."""
    if agent.release().hash != new.hash:
        raise ApplyError(f"the address does not lead to {new.title}")
    if problems := agent.problems():
        raise ApplyError("the smoke test failed:\n  " + "\n  ".join(problems))


def _go_back(
    old: Release,
    agent: Agent,
    deployer: Deployer,
    replaced: bool,
    tell: Tell,
    error: BaseException,
) -> None:
    try:
        if replaced:
            tell(f"going back to {old.title}")
            deployer.start(old)
        agent.set_open(old, True)
    except Exception as second:
        raise ApplyError(
            f"{error}\ngoing back failed too: {second}\n"
            f"{old.title} has to be started and opened by hand. No case was changed."
        ) from error
    tell(f"{old.title} is open again")
