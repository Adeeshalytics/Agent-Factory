"""The service around a release, with PostgreSQL but a bank in memory."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from fraud_triage.graph import build_graph
from fraud_triage.state import FIELDS
from fraud_triage.tools import OpenCaseResult
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from examples.handwritten.fraud_agent import FakeBank
from forge.lock.release import read_lock
from runtime.models import FakeModel
from runtime.service.app import create_app
from runtime.service.cases import Cases, Pool, Refused
from tests.agents.releases import BankTools, fixed_rules
from tests.conftest import DATABASE_URL
from tests.plan.build import AGENT

TOKEN = {"Authorization": "Bearer secret"}


@pytest.fixture(scope="module")
def pool(checkpoint_tables: None) -> Iterator[Pool]:
    options = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
    with ConnectionPool(
        DATABASE_URL, connection_class=Connection[DictRow], kwargs=options, min_size=1, max_size=4
    ) as pool:
        yield pool


class Bank(BankTools):
    """Remembers the keys, and can fail right after a write or take its time."""

    def __init__(self) -> None:
        super().__init__(FakeBank())
        self.keys: list[str] = []
        self.fail = False
        self.hold = threading.Event()
        self.hold.set()

    def open_case(self, *, alert_id: str, risk: str, idempotency_key: str) -> OpenCaseResult:
        self.keys.append(idempotency_key)
        assert self.hold.wait(20)
        if self.fail:
            raise RuntimeError("the line dropped")
        return super().open_case(alert_id=alert_id, risk=risk, idempotency_key=idempotency_key)


class Running:
    """One release of an agent that no other test uses."""

    def __init__(self, pool: Pool, agent: str, build: Callable[..., Any] = build_graph) -> None:
        self.bank = Bank()
        self.lock: dict[str, Any] = {
            "hash": "sha256:1",
            **read_lock(AGENT / "releases" / "1.0.0.lock").model_dump(mode="json"),
        }
        self.graph = build(self.bank, fixed_rules, PostgresSaver(pool))
        self.cases = Cases(pool, self.graph, agent, "1.0.0")
        self.cases.prepare()
        self.http = TestClient(create_app(self.cases, FIELDS, {}, self.lock, "secret"))

    def pause(self) -> str:
        started = self.http.post("/v1/cases", json={"alert_id": "alert-1"})
        assert started.status_code == 201, started.text
        assert started.json()["status"] == "paused"
        return str(started.json()["id"])

    def answer(self, case: str, answer: str = "escalate") -> Any:
        return self.http.post(f"/v1/cases/{case}/decision", json={"answer": answer})

    def intake(self, is_open: bool, release: str = "sha256:1") -> Any:
        body = {"open": is_open, "release": release}
        return self.http.put("/admin/intake", json=body, headers=TOKEN)


@pytest.fixture
def agent() -> str:
    return f"test-{uuid4()}"


@pytest.fixture
def running(pool: Pool, agent: str) -> Running:
    release = Running(pool, agent)
    release.cases.set_open(True)
    return release


def renamed(tools: Any, model: FakeModel, saver: PostgresSaver, *, moves: bool) -> Any:
    """The next release: both the approval and the write have new names."""
    from fraud_triage.nodes import Nodes
    from fraud_triage.state import State
    from langgraph.graph import END, START, StateGraph

    nodes = Nodes(tools, model)
    graph = StateGraph(State)
    names = [("human_review", "file_case")]
    names += [("analyst_check", "file_case")] if moves else []
    graph.add_node("file_case", nodes.open_case)
    graph.add_edge("file_case", END)
    if moves:
        graph.add_node("open_case", nodes.open_case)
        graph.add_edge("open_case", END)
    for review, file in names:
        graph.add_node(review, nodes.analyst_check)
        routes: dict[Any, str] = {"clear": END, "escalate": file}
        graph.add_conditional_edges(review, nodes.after_analyst_check, routes)
    graph.add_edge(START, "human_review")
    return graph.compile(checkpointer=saver)


def test_a_case_pauses_and_finishes(running: Running) -> None:
    case = running.pause()
    waiting = running.http.get(f"/v1/cases/{case}").json()
    assert waiting["step"] == "analyst_check"
    assert waiting["question"] == {"alert_id": "alert-1", "risk": "medium"}

    done = running.answer(case).json()

    assert (done["status"], done["step"]) == ("finished", None)
    assert running.bank.bank.opened == [{"alert_id": "alert-1", "risk": "medium"}]  # type: ignore[attr-defined]
    assert running.answer(case).status_code == 409
    assert running.answer("nothing").status_code == 404


def test_a_wrong_answer_changes_nothing(running: Running) -> None:
    case = running.pause()

    refused = running.answer(case, "maybe")

    assert (refused.status_code, "clear, escalate" in refused.text) == (422, True)
    assert running.answer(case, "clear").json()["status"] == "finished"


@pytest.mark.parametrize("given", [{}, {"alert_id": 5}, {"alert_id": "alert-1", "risk": "low"}])
def test_a_case_takes_only_what_it_requires(running: Running, given: dict[str, Any]) -> None:
    assert running.http.post("/v1/cases", json=given).status_code == 422
    assert running.cases.unfinished() == []


def test_admin_needs_the_token(running: Running) -> None:
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert running.http.get("/admin/cases", headers=headers).status_code == 401
        body = {"open": False, "release": "sha256:1"}
        assert running.http.put("/admin/intake", json=body, headers=headers).status_code == 401
    assert running.cases.is_open()


def test_a_new_agent_starts_closed(pool: Pool, agent: str) -> None:
    release = Running(pool, agent)

    refused = release.http.post("/v1/cases", json={"alert_id": "alert-1"})

    assert (refused.status_code, refused.headers["Retry-After"]) == (503, "5")


def test_closing_holds_back_new_cases_and_answers(running: Running) -> None:
    case = running.pause()

    assert running.intake(False, release="sha256:other").status_code == 409
    assert running.intake(False).status_code == 200

    assert running.http.post("/v1/cases", json={"alert_id": "alert-1"}).status_code == 503
    assert running.answer(case).status_code == 503
    assert running.http.get("/admin/cases", headers=TOKEN).json() == {
        "release": "sha256:1",
        "open": False,
        "cases": [{"id": case, "status": "paused", "step": "analyst_check"}],
    }
    running.intake(True)
    assert running.answer(case).json()["status"] == "finished"


def test_closing_waits_for_the_work_under_way(running: Running) -> None:
    case = running.pause()
    running.bank.hold.clear()
    answering = threading.Thread(target=running.answer, args=[case])
    answering.start()
    while not running.bank.keys:
        time.sleep(0.01)

    with pytest.raises(Refused, match="1 cases are still running"):
        running.cases.set_open(False, wait=0.2)
    running.bank.hold.set()
    running.cases.set_open(False)

    assert running.cases.unfinished() == []
    answering.join()


def test_a_failed_write_is_retried_with_the_same_key(running: Running) -> None:
    case = running.pause()
    running.bank.fail = True
    failed = running.answer(case).json()
    assert (failed["status"], failed["step"]) == ("failed", "open_case")

    running.bank.fail = False
    done = running.http.post(f"/v1/cases/{case}/retry").json()

    assert done["status"] == "finished"
    assert len(running.bank.keys) == 2
    assert len(set(running.bank.keys)) == 1


def test_a_release_refuses_a_case_it_would_lose(running: Running, pool: Pool, agent: str) -> None:
    case = running.pause()
    after = Running(pool, agent, lambda *parts: renamed(*parts, moves=False))

    refused = after.answer(case)

    assert (refused.status_code, "does not know the step" in refused.text) == (409, True)
    [problem] = after.cases.lost()
    assert problem == f'case {case} waits at "analyst_check", which this release does not know'
    # Nothing was lost: the old release still finishes it.
    assert running.answer(case).json()["status"] == "finished"


def test_old_names_carry_paused_cases_and_failed_writes(
    running: Running, pool: Pool, agent: str
) -> None:
    paused, failed = running.pause(), running.pause()
    running.bank.fail = True
    running.answer(failed)
    [key] = running.bank.keys
    after = Running(pool, agent, lambda *parts: renamed(*parts, moves=True))
    assert after.cases.lost() == []

    assert after.answer(paused).json()["status"] == "finished"
    assert after.http.post(f"/v1/cases/{failed}/retry").json()["status"] == "finished"

    # The bank may have carried out the first attempt, so the retry must not look like a new one.
    assert after.bank.keys[1] == key


def test_cases_left_running_by_a_dead_process_are_settled(
    running: Running, pool: Pool, agent: str
) -> None:
    case = running.pause()
    with pool.connection() as db:
        db.execute("UPDATE cases SET status = 'running' WHERE id = %s", [case])
        db.execute(
            "INSERT INTO cases (agent, id, status, step, release)"
            " VALUES (%s, 'never-saved', 'running', 'gather_context', '1.0.0')",
            [agent],
        )

    after = Running(pool, agent)

    # The second one has nothing to go on from, so it must not hold up every upgrade.
    assert after.cases.unfinished() == [{"id": case, "status": "paused", "step": "analyst_check"}]
    assert after.http.post("/v1/cases/never-saved/retry").status_code == 409


def test_the_check_names_a_missing_tool_server(running: Running) -> None:
    problems = running.http.get("/admin/check", headers=TOKEN).json()["problems"]

    assert problems == ['no address is set for the tool server "bank"']
