"""Two releases of one agent at the same time, behind the router."""

import threading
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fraud_triage.graph import build_graph

from runtime.service.callbacks import Callbacks
from runtime.service.problems import Refused
from runtime.service.releases import Releases
from runtime.service.router import create_router
from runtime.service.store import Pool
from tests.service.identity import Client, Identity
from tests.service.test_service import Running, agent, pool, renamed

__all__ = ["agent", "pool"]


def other(*parts: Any) -> Any:
    """A release that cannot take over a paused case."""
    return renamed(*parts, moves=False)


class World:
    """The router, with releases that it reaches without a network."""

    def __init__(self, pool: Pool, agent: str) -> None:
        self.pool, self.agent = pool, agent
        self.up: dict[str, Running] = {}
        # Runs once, just before a release gets a request.
        self.meanwhile: Callable[[], object] | None = None
        self.asked: list[str] = []
        http = httpx.Client(transport=httpx.MockTransport(self._answer))
        releases = Releases(pool, agent, "http://agent-{release}", http, "secret")
        self.identity = Identity()
        # The receivers of callbacks, and how often each client has asked.
        self.received: list[httpx.Request] = []
        self.receiver_says = 204
        outside = httpx.Client(transport=httpx.MockTransport(self._receive))
        self.callbacks = Callbacks(pool, agent, outside, delays=(0, 0))
        self.limits: list[tuple[str, str]] = []
        self.app = create_router(releases, self.callbacks, self.identity.sign_in(), self)
        self.http = self.client()

    def client(self, *who: str) -> Client:
        return Client(self.app, headers=self.identity.headers(*who))

    def take(self, client: str, limit: str) -> None:
        self.limits.append((client, limit))

    def _receive(self, request: httpx.Request) -> httpx.Response:
        self.received.append(request)
        return httpx.Response(self.receiver_says)

    def done(self, accepted: Any) -> Any:
        """The case after its job, or the refusal."""
        if accepted.status_code != 202:
            return accepted
        for release in list(self.up.values()):
            release.work()
        return self.http.get(f"/v1/cases/{accepted.json()['id']}")

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if self.meanwhile:
            happen, self.meanwhile = self.meanwhile, None
            happen()
        version = request.url.host.removeprefix("agent-").replace("-", ".")
        self.asked.append(version)
        if version not in self.up:
            raise httpx.ConnectError("nobody is there", request=request)
        path = request.url.raw_path.decode()
        sent = self.up[version].http.request(
            request.method, path, content=request.content, headers=request.headers
        )
        return httpx.Response(sent.status_code, content=sent.content, headers=sent.headers)

    def add(self, version: str, build: Callable[..., Any] = build_graph) -> Running:
        self.up[version] = Running(self.pool, self.agent, build, version)
        return self.up[version]

    def start(self) -> Any:
        return self.done(self.http.post("/v1/cases", json={"alert_id": "alert-1"}))

    def answer(self, case: str, answer: str = "escalate") -> Any:
        return self.done(self.http.post(f"/v1/cases/{case}/decision", json={"answer": answer}))

    def get(self, case: str) -> Any:
        return self.http.get(f"/v1/cases/{case}").json()

    def states(self) -> dict[str, str]:
        found = self.http.get("/admin/releases").json()["releases"]
        return {each["release"]: each["state"] for each in found}


@pytest.fixture
def world(pool: Pool, agent: str) -> World:
    world = World(pool, agent)
    world.add("1.0.0").cases.open()
    return world


def test_each_case_is_finished_by_the_release_that_started_it(world: World) -> None:
    before = world.start().json()["id"]
    old, new = world.up["1.0.0"], world.add("2.0.0", other)
    new.cases.open(after="1.0.0")
    after = world.start().json()["id"]

    assert (world.get(before)["release"], world.get(before)["step"]) == ("1.0.0", "analyst_check")
    assert (world.get(after)["release"], world.get(after)["step"]) == ("2.0.0", "human_review")
    assert not old.cases.is_over()
    for case in (before, after):
        assert world.answer(case).json()["status"] == "finished"

    assert (len(old.bank.keys), len(new.bank.keys)) == (1, 1)
    # The last case of the old release is finished, so it may go, and nothing is lost with it.
    assert old.cases.is_over() and not new.cases.is_over()
    assert world.states() == {"1.0.0": "retired", "2.0.0": "open"}
    del world.up["1.0.0"]
    assert world.get(before)["status"] == "finished"
    assert world.answer(before).status_code == 409


def test_a_failed_case_keeps_its_release(world: World) -> None:
    case = world.start().json()["id"]
    old = world.up["1.0.0"]
    old.bank.fail = True
    assert world.answer(case).json()["status"] == "failed"
    world.add("2.0.0", other).cases.open(after="1.0.0")
    assert not old.cases.is_over()

    old.bank.fail = False
    assert world.done(world.http.post(f"/v1/cases/{case}/retry")).json()["status"] == "finished"

    assert len(set(old.bank.keys)) == 1
    assert old.cases.is_over()


def test_three_releases_at_once(world: World) -> None:
    first = world.start().json()["id"]
    world.add("2.0.0", other).cases.open(after="1.0.0")
    second = world.start().json()["id"]
    # An upgrade in place takes the cases of the release it replaces, and no others.
    world.up["2.0.0"].cases.close()
    assert world.answer(first, "maybe").status_code == 422
    world.add("2.0.1", other).cases.open(after="2.0.0", take_cases=True)

    assert world.states() == {"1.0.0": "draining", "2.0.0": "retired", "2.0.1": "open"}
    assert [world.get(case)["release"] for case in (first, second)] == ["1.0.0", "2.0.1"]
    for case in (first, second):
        assert world.answer(case).json()["status"] == "finished"


@pytest.mark.parametrize("take_cases", [False, True])
def test_a_switch_between_finding_and_asking_a_release(world: World, take_cases: bool) -> None:
    case = world.start().json()["id"]
    old, new = world.up["1.0.0"], world.add("1.0.1")

    def switch() -> None:
        if take_cases:
            old.cases.close()
        new.cases.open(after="1.0.0", take_cases=take_cases)

    world.asked.clear()
    if take_cases:
        world.meanwhile = switch
        assert world.answer(case).json()["release"] == "1.0.1"
    else:
        world.meanwhile = switch
        assert world.start().json()["release"] == "1.0.1"

    # The last one is the look at the case after its job.
    assert world.asked == ["1.0.0", "1.0.1", "1.0.1"]


def test_a_handed_over_case_is_not_run_twice(world: World, monkeypatch: Any) -> None:
    """The case changes hands after its work is done, but before the answer is on its way."""
    old, new = world.up["1.0.0"], world.add("1.0.1")
    settle = old.cases._settle

    def settle_and_switch(*job: Any) -> None:
        settle(*job)
        old.cases.close()
        new.cases.open(after="1.0.0", take_cases=True)

    monkeypatch.setattr(old.cases, "_settle", settle_and_switch)
    world.asked.clear()

    started = world.start()

    assert (started.json()["status"], started.json()["release"]) == ("paused", "1.0.1")
    assert world.asked == ["1.0.0", "1.0.1"]


def test_a_release_leaves_the_cases_of_another_alone(world: World, pool: Pool, agent: str) -> None:
    case = world.start().json()["id"]
    old = world.up["1.0.0"]
    old.bank.hold.clear()
    answering = threading.Thread(target=world.answer, args=[case])
    answering.start()
    while not old.bank.keys:
        pass

    # Starting must not settle a case that the other release is running at this moment.
    new = world.add("2.0.0", other)
    assert [each["status"] for each in new.cases.unfinished("1.0.0")] == ["running"]
    assert new.answer(case).status_code == 421
    new.cases.open(after="1.0.0")
    assert not old.cases.is_over()

    old.bank.hold.set()
    answering.join()
    assert world.get(case)["status"] == "finished"
    assert old.cases.is_over()


def test_only_a_clean_switch_is_allowed(world: World) -> None:
    world.start()
    new = world.add("2.0.0")
    with pytest.raises(Refused, match="has to be closed"):
        new.cases.open(after="1.0.0", take_cases=True)
    with pytest.raises(Refused, match="the current release is 1.0.0, not None"):
        new.cases.open()
    with pytest.raises(Refused, match="2.0.0 is new, not the current one"):
        new.cases.close()
    assert world.states() == {"1.0.0": "open", "2.0.0": "new"}

    new.cases.open(after="1.0.0")
    new.cases.open(after="1.0.0")  # The answer to the first try may have been lost.

    with pytest.raises(Refused, match="has been replaced already"):
        world.up["1.0.0"].cases.open(after="2.0.0")


def test_the_router_says_when_nobody_answers(world: World) -> None:
    case = world.start().json()["id"]
    del world.up["1.0.0"]

    refused = world.answer(case)

    assert (refused.status_code, refused.headers["Retry-After"]) == (503, "5")
    assert world.http.get("/v1/cases/nothing").status_code == 404
    assert world.http.post(f"/v1/cases/{case}/delete").status_code == 404


def test_a_request_that_may_have_worked_is_not_sent_again(world: World) -> None:
    def drop() -> None:
        world.asked.append("dropped")
        raise httpx.ReadTimeout("too slow")

    world.meanwhile = drop
    world.asked.clear()

    assert world.start().status_code == 502
    assert world.asked == ["dropped"]


def test_admin_calls_reach_the_release_they_name(world: World) -> None:
    case = world.start().json()["id"]
    world.add("2.0.0", other)
    url = "/admin/releases/{}/{}"
    get = world.http.get

    assert get(url.format("9.9.9", "lock")).status_code == 404
    assert get(url.format("1.0.0", "cases")).status_code == 404
    check = get(url.format("2.0.0", "check?cases_of=1.0.0")).json()["problems"]
    assert any(case in problem for problem in check)
    [waiting] = get("/admin/cases?status=paused").json()["cases"]
    assert (waiting["id"], waiting["release"]) == (case, "1.0.0")
