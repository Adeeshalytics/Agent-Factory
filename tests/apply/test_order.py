"""What apply does at each point where an upgrade can go wrong."""

from collections.abc import Callable
from typing import Any

import pytest

from forge.apply.agent import AgentError
from forge.apply.compose import DeployError
from forge.apply.upgrade import (
    ApplyError,
    NewPlanNeeded,
    SavedPlan,
    apply,
    findings_of,
)
from forge.lock.release import Release
from forge.plan.check import compare
from tests.plan.build import Parts, release
from tests.plan.test_rules import rename_approval, rename_approval_with_move

OLD = release()


def version(parts: Parts) -> None:
    parts.spec["version"] = "2.0.0"


SAFE = release(rename_approval_with_move, version)
RENAMED = release(rename_approval, version)


class World:
    """An agent and its host. Fails where it is told to, and remembers what happened."""

    def __init__(self, running: Release | None = OLD, **fails: Exception) -> None:
        self.running = running
        self.open = True
        self.cases = {"analyst_check": 12}
        self.found: list[str] = []
        self.images = {OLD.hash}
        self.fails = fails
        self.did: list[str] = []

    def _do(self, name: str) -> None:
        self.did.append(name)
        if name in self.fails:
            raise self.fails[name]

    def release(self) -> Release:
        assert self.running is not None
        return self.running

    def waiting(self) -> dict[str, int]:
        return self.cases

    def problems(self) -> list[str]:
        return self.found if self.running != OLD else []

    def set_open(self, release: Release, is_open: bool) -> None:
        assert release == self.running
        self._do(f"{'open' if is_open else 'close'}_{release.spec.version[0]}")
        self.open = is_open

    def build(self, release: Release) -> None:
        self._do("build")
        self.images.add(release.hash)

    def has(self, release: Release) -> bool:
        return release.hash in self.images

    def is_deployed(self) -> bool:
        return self.running is not None

    def start(self, release: Release) -> None:
        assert not self.open or self.running is None, "replaced while open"
        self.running = release
        self._do(f"start_{release.spec.version[0]}")


def saved(new: Release = SAFE, cases: dict[str, int] | None = None) -> SavedPlan:
    plan = compare(OLD, new, cases or {"analyst_check": 12})
    return SavedPlan("agent.yaml", "http://agent", new.hash, OLD.hash, findings_of(plan))


def run(world: World, plan: SavedPlan | None = None, new: Release = SAFE) -> None:
    apply(plan or saved(), new, world, world, lambda text: None)


def test_a_good_upgrade() -> None:
    world = World()

    run(world)

    assert world.did == ["build", "close_1", "start_2", "open_2"]
    assert (world.running, world.open) == (SAFE, True)


def test_more_cases_at_a_safe_step_change_nothing() -> None:
    world = World()
    world.cases = {"analyst_check": 40}

    run(world)

    assert world.running == SAFE


def test_a_case_that_paused_after_the_plan_stops_the_upgrade() -> None:
    # Nobody waited at the renamed step, so the plan was only a warning.
    plan = saved(RENAMED, {"analyst_check": 0})
    assert plan.findings[0][0] == "WARNING"
    world = World()
    world.cases = {"analyst_check": 1}

    with pytest.raises(NewPlanNeeded, match="waiting cases have changed"):
        run(world, plan, RENAMED)

    assert world.did == ["build", "close_1", "open_1"]
    assert (world.running, world.open) == (OLD, True)


def break_smoke_test(world: World) -> None:
    world.found = ['tool "open_case" is not the one this release was built for']


@pytest.mark.parametrize(
    ("fails", "change", "error", "did"),
    [
        ({"build": DeployError("no disk")}, None, "no disk", ["build"]),
        ({"close_1": AgentError("busy")}, None, "busy", ["build", "close_1", "open_1"]),
        (
            {"start_2": DeployError("unhealthy")},
            None,
            "unhealthy",
            ["build", "close_1", "start_2", "start_1", "open_1"],
        ),
        (
            {},
            break_smoke_test,
            "smoke test failed",
            ["build", "close_1", "start_2", "start_1", "open_1"],
        ),
        (
            {"start_2": KeyboardInterrupt()},
            None,
            None,
            ["build", "close_1", "start_2", "start_1", "open_1"],
        ),
    ],
)
def test_every_failure_leaves_the_old_release_open(
    fails: dict[str, Any], change: Callable[[World], None] | None, error: str | None, did: list[str]
) -> None:
    world = World(**fails)
    if change:
        change(world)

    with pytest.raises(BaseException, match=error):
        run(world)

    assert world.did == did
    assert (world.running, world.open) == (OLD, True)


def test_there_is_no_way_back_once_the_new_release_may_be_open() -> None:
    world = World(open_2=AgentError("timeout"))

    with pytest.raises(ApplyError, match="run forge apply again"):
        run(world)

    assert world.running == SAFE
    world.fails.clear()
    run(world)
    assert (world.running, world.open, world.did[-1]) == (SAFE, True, "open_2")


def test_a_failed_way_back_says_what_to_do() -> None:
    world = World(start_2=DeployError("unhealthy"), start_1=DeployError("no memory"))

    with pytest.raises(ApplyError) as failed:
        run(world)

    for part in ("unhealthy", "no memory", "fraud-triage 1.0.0 has to be started", "No case was"):
        assert part in str(failed.value)


def test_a_plan_is_only_good_for_the_releases_it_compared() -> None:
    other = release(lambda parts: parts.spec.update(version="1.5.0"))
    with pytest.raises(NewPlanNeeded, match="new release has changed"):
        run(World(), new=other)
    with pytest.raises(NewPlanNeeded, match="another release is running"):
        run(World(running=other))
    with pytest.raises(NewPlanNeeded, match="another release is running"):
        run(World(running=None))


def test_no_upgrade_without_an_image_to_go_back_to() -> None:
    world = World()
    world.images.clear()

    with pytest.raises(ApplyError, match="no way back"):
        run(world)

    assert world.did == ["build"]


def test_the_first_release_has_nothing_to_go_back_to() -> None:
    world = World(running=None)
    world.open = False

    run(world, SavedPlan("agent.yaml", "http://agent", SAFE.hash, None, []))

    assert world.did == ["build", "start_2", "open_2"]
