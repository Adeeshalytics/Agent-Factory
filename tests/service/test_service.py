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
from forge.lock.release import current
from runtime.models import FakeModel
from runtime.results import result_fields
from runtime.service.__main__ import about
from runtime.service.app import create_app
from runtime.service.cases import Cases
from runtime.service.leases import LeasedSaver
from runtime.service.problems import Refused
from runtime.service.store import Pool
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


def expire(pool: Pool, agent: str) -> None:
    """The time passes that a worker has to renew its leases."""
    with pool.connection() as db:
        db.execute("UPDATE jobs SET lease_until = now() - interval '1s' WHERE agent = %s", [agent])


class Running:
    """One release of an agent that no other test uses."""

    def __init__(
        self,
        pool: Pool,
        agent: str,
        build: Callable[..., Any] = build_graph,
        version: str = "1.0.0",
    ) -> None:
        self.bank = Bank()
        self.version = version
        self.lock: dict[str, Any] = {
            "hash": "sha256:1",
            **current(AGENT / "agent.yaml").model_dump(mode="json"),
        }
        self.graph = build(self.bank, fixed_rules, LeasedSaver(pool))
        results = result_fields(self.lock)
        self.cases = Cases(pool, self.graph, agent, version, None, results)
        self.cases.prepare()
        app = create_app(
            self.cases, FIELDS, {}, self.lock, "secret", ["name"], about=about("fraud_triage")
        )
        self.http = TestClient(app, headers=TOKEN)

    def work(self) -> None:
        """What the threads of the service do."""
        while self.cases.work():
            pass

    def done(self, accepted: Any) -> Any:
        """The case after its job, or the refusal."""
        if accepted.status_code != 202:
            return accepted
        self.work()
        return self.http.get(f"/v1/cases/{accepted.json()['id']}")

    def pause(self) -> str:
        started = self.done(self.http.post("/v1/cases", json={"alert_id": "alert-1"}))
        assert started.json()["status"] == "paused"
        return str(started.json()["id"])

    def answer(self, case: str, answer: str = "escalate") -> Any:
        return self.done(self.http.post(f"/v1/cases/{case}/decision", json={"answer": answer}))

    def retry(self, case: str) -> Any:
        return self.done(self.http.post(f"/v1/cases/{case}/retry"))

    def admin(self, action: str, **body: Any) -> Any:
        return self.http.post(f"/admin/{action}", json=body, headers=TOKEN)


@pytest.fixture
def agent() -> str:
    return f"test-{uuid4()}"


@pytest.fixture
def running(pool: Pool, agent: str) -> Running:
    release = Running(pool, agent)
    release.cases.open()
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
    graph.add_node("gather_context", nodes.gather_context)
    graph.add_node("check_sanctions", nodes.check_sanctions)
    graph.add_node("assess", nodes.assess)
    graph.add_edge(START, "gather_context")
    graph.add_edge("gather_context", "check_sanctions")
    graph.add_edge("check_sanctions", "assess")
    graph.add_edge("assess", "human_review")
    return graph.compile(checkpointer=saver)


def test_a_case_pauses_and_finishes(running: Running) -> None:
    case = running.pause()
    waiting = running.http.get(f"/v1/cases/{case}").json()
    assert waiting["step"] == "analyst_check"
    known = {"alert_id": "alert-1", "risk": "medium", "sanctions": "clear"}
    question = waiting["question"]
    assert question.pop("context")["about"] == {"customer_id": "customer-1"}
    assert question == {**known, "missing": []}

    done = running.answer(case).json()

    assert (done["status"], done["step"]) == ("finished", None)
    # What was worked out and done, but nothing about the customer.
    assert done["result"].keys() == {"case_ref", "decision", "risk", "sanctions"}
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
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}):
        assert running.http.get("/admin/lock", headers=headers).status_code == 401
        assert running.http.post("/admin/close", headers=headers).status_code == 401
        # Somebody who found a way past the router.
        assert running.http.post("/v1/cases", headers=headers, json={}).status_code == 401
    running.pause()


def test_a_new_release_takes_nothing_until_it_is_opened(pool: Pool, agent: str) -> None:
    release = Running(pool, agent)

    assert release.http.post("/v1/cases", json={"alert_id": "alert-1"}).status_code == 421
    release.cases.open()
    release.pause()


def test_closing_holds_back_new_cases_and_answers(running: Running) -> None:
    case = running.pause()

    for _ in range(2):  # Closing twice is fine: an upgrade may be tried again.
        assert running.admin("close").status_code == 200

    refused = running.http.post("/v1/cases", json={"alert_id": "alert-1"})
    assert (refused.status_code, refused.headers["Retry-After"]) == (503, "5")
    assert running.answer(case).status_code == 503
    assert running.admin("open").status_code == 200
    assert running.answer(case).json()["status"] == "finished"


def test_closing_waits_for_the_work_under_way(running: Running) -> None:
    case = running.pause()
    running.bank.hold.clear()
    answering = threading.Thread(target=running.answer, args=[case])
    answering.start()
    while not running.bank.keys:
        time.sleep(0.01)

    with pytest.raises(Refused, match="1 cases are still running"):
        running.cases.close(wait=0.2)
    running.bank.hold.set()
    running.cases.close()

    assert running.cases.unfinished() == []
    answering.join()


def test_a_failed_write_is_retried_with_the_same_key(running: Running) -> None:
    case = running.pause()
    running.bank.fail = True
    failed = running.answer(case).json()
    assert (failed["status"], failed["step"]) == ("failed", "open_case")

    running.bank.fail = False
    done = running.retry(case).json()

    assert done["status"] == "finished"
    assert len(running.bank.keys) == 2
    assert len(set(running.bank.keys)) == 1


def test_a_release_refuses_a_case_it_would_lose(running: Running, pool: Pool, agent: str) -> None:
    case = running.pause()
    after = Running(pool, agent, lambda *parts: renamed(*parts, moves=False), "2.0.0")

    [problem] = after.cases.lost("1.0.0")
    assert problem == f'case {case} waits at "analyst_check", which this release does not know'
    # Even if somebody hands it over all the same.
    running.cases.close()
    after.cases.open(after="1.0.0", take_cases=True)
    refused = after.answer(case)

    assert (refused.status_code, "does not know the step" in refused.text) == (409, True)
    assert after.http.get(f"/v1/cases/{case}").json()["status"] == "paused"


def test_old_names_carry_paused_cases_and_failed_writes(
    running: Running, pool: Pool, agent: str
) -> None:
    paused, failed = running.pause(), running.pause()
    running.bank.fail = True
    running.answer(failed)
    [key] = running.bank.keys
    after = Running(pool, agent, lambda *parts: renamed(*parts, moves=True), "2.0.0")
    assert after.cases.lost("1.0.0") == []
    running.cases.close()
    after.cases.open(after="1.0.0", take_cases=True)

    assert after.answer(paused).json()["status"] == "finished"
    assert after.retry(failed).json()["status"] == "finished"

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
    assert after.retry("never-saved").status_code == 409


def test_the_check_names_a_missing_tool_server(running: Running) -> None:
    problems = running.http.get("/admin/check", headers=TOKEN).json()["problems"]

    assert problems == [
        'no address is set for the tool server "bank"',
        'no address is set for the agent "sanctions-check"',
        "no address is set for the context store",
    ]


def test_the_record_of_a_case_holds_every_step_but_nothing_redacted(running: Running) -> None:
    case = running.pause()
    assert running.http.get("/admin/cases/nope/record", headers=TOKEN).status_code == 404
    running.answer(case)

    record = running.http.get(f"/admin/cases/{case}/record", headers=TOKEN).json()

    wrote = {each["step"]: each["wrote"] for each in record["steps"]}
    steps = ["gather_context", "check_sanctions", "assess", "analyst_check", "open_case"]
    assert list(wrote) == ["__start__", *steps]
    assert wrote["__start__"] == {"alert_id": "alert-1"}
    assert wrote["analyst_check"] == {"decision": "escalate"}
    assert "id" in wrote["gather_context"]["customer"]
    assert "name" not in wrote["gather_context"]["customer"]
