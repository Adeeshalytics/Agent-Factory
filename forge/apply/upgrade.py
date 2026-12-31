"""Puts a new release in front of a running one, or leaves the old one as it was.

The new release starts next to the old one and gets no case before it has passed its smoke test.
The old one hands over its waiting cases, or stays until it has finished them.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from forge.apply.agent import AgentError, AgentRefused
from forge.lock.release import LockError, Release, current, lock_path, read_lock
from forge.plan.check import Plan, compare

FORMAT = "plan/v4"

Tell = Callable[[str], None]


class ApplyError(Exception):
    """The upgrade did not happen."""


class NewPlanNeeded(ApplyError):
    """What was judged is not what is there now."""


class Unclear(ApplyError):
    """Nobody knows whether the new release has taken over, so nothing may be undone."""


class Agent(Protocol):
    def states(self) -> dict[str, str]: ...
    def current(self) -> Release | None: ...
    def lock(self, version: str) -> Release: ...
    def waiting(self) -> dict[str, dict[str, int]]: ...
    def check(self, version: str, cases_of: str | None = None) -> tuple[list[str], list[str]]: ...
    def close(self, version: str) -> None: ...
    def open(self, version: str, after: str | None = None, take_cases: bool = False) -> None: ...


class Deployer(Protocol):
    def build(self, release: Release) -> None: ...
    def is_deployed(self) -> bool: ...
    def start_router(self) -> None: ...
    def start(self, release: Release) -> None: ...
    def stop(self, version: str) -> None: ...
    def started(self) -> list[str]: ...


@dataclass(frozen=True)
class SavedPlan:
    """What somebody has looked at. Only that may be applied."""

    spec: str
    url: str
    new: str
    # Nothing for a first deployment.
    old: str | None
    # Before any scenario was run, so that they can be compared again without running one.
    findings: list[list[str]]
    # Whether somebody has to accept warnings first.
    needs_a_look: bool
    # Whether the old release stays to finish its cases.
    side_by_side: bool = False
    # Whether the agent runs in Kubernetes, and not in Docker Compose.
    kubernetes: bool = False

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
    old = agent.current() if deployer.is_deployed() else None
    if old is not None and old.hash == new.hash:
        # An earlier attempt may have stopped halfway.
        tell(f"{new.title} is already the current release")
        _check(new, agent, tell)
        agent.open(new.spec.version)
        _clean_up(agent, deployer, tell)
        return
    if (old.hash if old else None) != saved.old:
        raise NewPlanNeeded("another release is running than when the plan was made")

    tell(f"building {new.title}")
    deployer.build(new)
    deployer.start_router()
    try:
        tell(f"starting {new.title}" + (f" next to {old.spec.version}" if old else ""))
        deployer.start(new)
        _check(new, agent, tell)
        if old and not saved.side_by_side:
            _close(old, new, saved, agent, tell)
        _switch(old, new, saved.side_by_side, agent)
    except Unclear:
        raise
    except BaseException as error:
        _go_back(old, new, agent, deployer, tell, error)
        raise
    tell(f"{new.title} is open")
    if old and saved.side_by_side:
        count = sum(agent.waiting().get(old.spec.version, {}).values())
        tell(f"{old.title} finishes its {count} waiting cases and then shuts down")
    _clean_up(agent, deployer, tell)


def _check(new: Release, agent: Agent, tell: Tell, cases_of: Release | None = None) -> None:
    """The smoke test: the right release, the tools it was built for, and every waiting case."""
    version = new.spec.version
    if agent.lock(version).hash != new.hash:
        raise ApplyError(f"the address does not lead to {new.title}")
    problems, notes = agent.check(version, cases_of.spec.version if cases_of else None)
    if not cases_of:
        for note in notes:
            tell(f"note: {note}")
    if problems:
        raise ApplyError("the smoke test failed:\n  " + "\n  ".join(problems))


def _close(old: Release, new: Release, saved: SavedPlan, agent: Agent, tell: Tell) -> None:
    """Hold everything still, and make sure that the plan is true for the cases there are now."""
    tell(f"closing {old.title}: new cases and answers have to wait")
    agent.close(old.spec.version)
    waiting = agent.waiting().get(old.spec.version, {})
    tell(f"{sum(waiting.values())} cases are waiting")
    fresh = compare(old, new, waiting)
    if fresh.is_blocked or findings_of(fresh) != saved.findings:
        raise NewPlanNeeded("the waiting cases have changed since the plan was made")
    _check(new, agent, tell, cases_of=old)


def _switch(old: Release | None, new: Release, side_by_side: bool, agent: Agent) -> None:
    """The point of no return: from here on the new release may change cases."""
    take_cases = old is not None and not side_by_side
    try:
        agent.open(new.spec.version, old.spec.version if old else None, take_cases)
    except AgentRefused:
        raise
    except BaseException as error:
        # The answer is missing, not necessarily the switch.
        try:
            if agent.states().get(new.spec.version) == "open":
                return
        except AgentError:
            pass
        raise Unclear(
            f"{new.title} may or may not have taken over: {error or type(error).__name__}\n"
            "run forge apply again to finish. Until then the agent may be closed"
        ) from error


def _go_back(
    old: Release | None,
    new: Release,
    agent: Agent,
    deployer: Deployer,
    tell: Tell,
    error: BaseException,
) -> None:
    """The old release has never stopped, so it only has to be opened again."""
    try:
        if old and agent.states()[old.spec.version] == "closed":
            agent.open(old.spec.version)
            tell(f"{old.title} is open again")
    except Exception as second:
        raise ApplyError(
            f"{error}\ngoing back failed too: {second}\n"
            f"{old.title if old else new.title} may still be closed. No case was changed: "
            "run forge apply again"
        ) from error
    finally:
        deployer.stop(new.spec.version)


def _clean_up(agent: Agent, deployer: Deployer, tell: Tell) -> None:
    """Remove releases that have no cases left, and those that never opened."""
    states = agent.states()
    for version in deployer.started():
        if states.get(version, "new") in ("new", "retired"):
            deployer.stop(version)
            tell(f"removed {version}")
