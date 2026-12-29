"""What apply does at each point where an upgrade can go wrong."""

from collections.abc import Callable
from typing import Any

import pytest

from forge.apply.agent import AgentError, AgentRefused
from forge.apply.compose import DeployError
from forge.apply.upgrade import (
    ApplyError,
    NewPlanNeeded,
    SavedPlan,
    Unclear,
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

    def __init__(self, running: Release | None = OLD, **fails: Any) -> None:
        self.up = {running.spec.version: running} if running else {}
        self.state = dict.fromkeys(self.up, "open")
        self.cases = {"analyst_check": 12}
        self.found: list[str] = []
        self.notes: list[str] = []
        self.fails = fails
        self.did: list[str] = []

    def _do(self, name: str) -> None:
        self.did.append(name)
        if name in self.fails:
            raise self.fails[name]

    # The agent

    def states(self) -> dict[str, str]:
        return self.state

    def current(self) -> Release | None:
        return next((self.up[v] for v, s in self.state.items() if s in ("open", "closed")), None)

    def lock(self, version: str) -> Release:
        return self.up[version]

    def waiting(self) -> dict[str, dict[str, int]]:
        return {"1.0.0": self.cases}

    def check(self, version: str, cases_of: str | None = None) -> tuple[list[str], list[str]]:
        self._do("check_cases" if cases_of else "check")
        return self.found, self.notes

    def close(self, version: str) -> None:
        self.state[version] = "closed"
        self._do(f"close_{version[0]}")

    def open(self, version: str, after: str | None = None, take_cases: bool = False) -> None:
        if after and self.state[version] == "new":
            assert self.state[after] == ("closed" if take_cases else "open")
        if not isinstance(self.fails.get(f"open_{version[0]}"), AgentRefused):
            if after:
                self.state[after] = "retired" if take_cases else "draining"
            self.state[version] = "open"
        self._do(f"open_{version[0]}")

    # Its host

    def build(self, release: Release) -> None:
        self._do("build")

    def is_deployed(self) -> bool:
        return bool(self.up)

    def start_router(self) -> None:
        self._do("router")

    def start(self, release: Release) -> None:
        self.up[release.spec.version] = release
        self.state.setdefault(release.spec.version, "new")
        self._do(f"start_{release.spec.version[0]}")

    def stop(self, version: str) -> None:
        del self.up[version]
        self._do(f"stop_{version[0]}")

    def started(self) -> list[str]:
        return list(self.up)


def saved(
    new: Release = SAFE, cases: dict[str, int] | None = None, side_by_side: bool = False
) -> SavedPlan:
    plan = compare(OLD, new, cases or {"analyst_check": 12}, side_by_side)
    return SavedPlan(
        spec="agent.yaml",
        url="http://agent",
        new=new.hash,
        old=OLD.hash,
        findings=findings_of(plan),
        needs_a_look=plan.needs_a_look,
        side_by_side=side_by_side,
    )


def run(world: World, plan: SavedPlan | None = None, new: Release = SAFE) -> None:
    apply(plan or saved(), new, world, world, lambda text: None)


STARTED = ["build", "router", "start_2", "check"]
CLOSED = [*STARTED, "close_1"]


def test_in_place_the_old_release_closes_only_for_the_switch() -> None:
    world = World()

    run(world)

    assert world.did == [*CLOSED, "check_cases", "open_2", "stop_1"]
    assert world.state == {"1.0.0": "retired", "2.0.0": "open"}


def test_side_by_side_nothing_closes() -> None:
    plan = saved(RENAMED, side_by_side=True)
    assert plan.findings == [["SAFE", 'step "analyst_check" renamed to "human_review"']]
    world = World()

    run(world, plan, RENAMED)

    assert world.did == [*STARTED, "open_2"]
    assert world.state == {"1.0.0": "draining", "2.0.0": "open"}
    assert set(world.up) == {"1.0.0", "2.0.0"}


def test_more_cases_at_a_safe_step_change_nothing() -> None:
    world = World()
    world.cases = {"analyst_check": 40}

    run(world)

    assert world.state["2.0.0"] == "open"


def test_a_case_that_paused_after_the_plan_stops_the_upgrade() -> None:
    # Nobody waited at the renamed step, so the plan was only a warning.
    plan = saved(RENAMED, {"analyst_check": 0})
    assert plan.findings[0][0] == "WARNING"
    world = World()
    world.cases = {"analyst_check": 1}

    with pytest.raises(NewPlanNeeded, match="waiting cases have changed"):
        run(world, plan, RENAMED)

    assert world.did == [*CLOSED, "open_1", "stop_2"]
    assert world.current() == OLD


def break_smoke_test(world: World) -> None:
    world.found = ['tool "open_case" is not the one this release was built for']


BACK = ["open_1", "stop_2"]


@pytest.mark.parametrize("side_by_side", [False, True])
@pytest.mark.parametrize(
    ("fails", "change", "error", "did"),
    [
        ({"build": DeployError("no disk")}, None, "no disk", ["build"]),
        ({"router": DeployError("port taken")}, None, "port taken", ["build", "router"]),
        ({"start_2": DeployError("ill")}, None, "ill", ["build", "router", "start_2", "stop_2"]),
        ({"start_2": KeyboardInterrupt()}, None, None, ["build", "router", "start_2", "stop_2"]),
        ({}, break_smoke_test, "smoke test failed", [*STARTED, "stop_2"]),
        ({"open_2": AgentRefused("no")}, None, "no", [*STARTED, "open_2", "stop_2"]),
    ],
)
def test_every_failure_leaves_the_old_release_open(
    fails: dict[str, Any],
    change: Callable[[World], None] | None,
    error: str | None,
    did: list[str],
    side_by_side: bool,
) -> None:
    world = World(**fails)
    if change:
        change(world)
    if "open_2" in fails and not side_by_side:
        did = [*CLOSED, "check_cases", "open_2", *BACK]

    with pytest.raises(BaseException, match=error):
        run(world, saved(side_by_side=side_by_side))

    assert world.did == did
    assert (world.current(), world.state["1.0.0"], set(world.up)) == (OLD, "open", {"1.0.0"})


@pytest.mark.parametrize("fails", ["close_1", "check_cases"])
def test_a_failure_while_closed_opens_the_old_release_again(fails: str) -> None:
    failures: dict[str, Any] = {fails: AgentError("busy")}
    world = World(**failures)

    with pytest.raises(AgentError, match="busy"):
        run(world)

    assert world.did[-2:] == BACK
    assert world.state["1.0.0"] == "open"


def test_a_lost_answer_to_the_switch_is_looked_up() -> None:
    world = World(open_2=AgentError("timeout"))

    run(world)

    assert world.state == {"1.0.0": "retired", "2.0.0": "open"}


def test_an_unknown_switch_is_never_undone() -> None:
    class Unreachable(World):
        def states(self) -> dict[str, str]:
            if self.did[-1] == "open_2" and self.fails:
                raise AgentError("still nothing")
            return super().states()

    world = Unreachable(open_2=AgentError("timeout"))

    with pytest.raises(Unclear, match="run forge apply again"):
        run(world)

    assert world.did[-1] == "open_2"
    assert set(world.up) == {"1.0.0", "2.0.0"}
    world.fails.clear()
    run(world)
    assert (world.did[-2:], world.current()) == (["open_2", "stop_1"], SAFE)


def test_an_upgrade_that_died_while_closed_can_be_run_again() -> None:
    world = World()
    world.start(SAFE)
    world.close("1.0.0")

    run(world)

    assert world.state == {"1.0.0": "retired", "2.0.0": "open"}


def test_a_failed_way_back_says_what_to_do() -> None:
    world = World(check_cases=DeployError("unhealthy"), open_1=AgentError("no memory"))

    with pytest.raises(ApplyError) as failed:
        run(world)

    for part in ("unhealthy", "no memory", "fraud-triage 1.0.0 may still be closed", "No case was"):
        assert part in str(failed.value)


def test_a_plan_is_only_good_for_the_releases_it_compared() -> None:
    other = release(lambda parts: parts.spec.update(version="1.5.0"))
    with pytest.raises(NewPlanNeeded, match="new release has changed"):
        run(World(), new=other)
    with pytest.raises(NewPlanNeeded, match="another release is running"):
        run(World(running=other))
    with pytest.raises(NewPlanNeeded, match="another release is running"):
        run(World(running=None))


def test_the_first_release() -> None:
    world = World(running=None)

    run(world, SavedPlan("agent.yaml", "http://agent", SAFE.hash, None, [], False))

    assert world.did == [*STARTED, "open_2"]


def test_an_upgrade_removes_what_an_earlier_one_left_behind() -> None:
    world = World()
    for version, state in {"0.9.0": "retired", "0.8.0": "draining", "0.7.0": "new"}.items():
        world.up[version], world.state[version] = OLD, state

    run(world)

    assert set(world.up) == {"0.8.0", "2.0.0"}
